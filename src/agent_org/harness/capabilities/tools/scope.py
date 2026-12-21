'''管理每个 Worker 独立的工具定义、有效绑定与在途调用。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from threading import Condition, RLock
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeVar
import sys

from ...log import record
from .batch import BatchHandler, BatchHook
from .contracts import ToolSpec, tool_spec
from .extensions import ToolExtensions
from .registry import ToolNamespace
from .schema import function_to_tool
from .snapshot import ToolSnapshot
from .validation import RUNTIME_FIELDS

if TYPE_CHECKING:
    from ...runtime import WorkerRuntime

T = TypeVar('T')


def register_group(
    registry: ToolNamespace,
    functions: Sequence[ToolSpec | Callable],
    extensions: ToolExtensions,
) -> Callable[[], None]:
    '''检查公开接口后整组注册。例如 remove = register_group(registry, [echo], extensions)。'''
    specs = tuple(tool_spec(function) for function in functions)
    extensions.tools([spec.function for spec in registry.specs()])
    for function in extensions.tools([spec.function for spec in specs]):
        fields = function_to_tool(function)['function']['parameters']['properties']
        if RUNTIME_FIELDS.intersection(fields):
            raise ValueError('TOOL_RUNTIME_FIELD_COLLISION: ' + function.__name__)
    return registry.register(specs)


class ToolScope:
    '''一个有效调用域。例如 scope = host.open_worker('报价').scope，随后传给 snapshot。'''

    def __init__(
        self,
        context: WorkerRuntime,
        registry: ToolNamespace,
        max_workers: int,
    ) -> None:
        '''用独立名称空间初始化。由运行时调用 ToolScope(self, common.fork(), workers)。'''
        self.context: WorkerRuntime = context
        self.registry: ToolNamespace = registry
        self.worker_id: str = context.worker_id
        self.max_workers: int = max_workers
        self.extensions: ToolExtensions = ToolExtensions()
        self.binding: object | None = None
        self.hooks: tuple[BatchHook, ...] = ()
        self.run_id: str | None = None
        self.step_id: str | None = None
        self._prepared_step: str | None = None
        self._batches: int = 0
        self._inflight_tools: dict[str, int] = {}
        self._remote_allowed: frozenset[str] | None = None
        self._remote_transforms: tuple[Callable, ...] = ()
        self.disabled: frozenset[str] = frozenset()
        self.closed: bool = False
        self._cleanup_error: Exception | None = None
        self._lock = RLock()
        self._drained: Condition = Condition(self._lock)

    def snapshot(
        self,
        selection: Collection[str] | None = None,
        *,
        publish: bool = True,
    ) -> ToolSnapshot:
        '''在同一份后端事实下固定工具与说明。例如 scope.snapshot(['skill'])。'''
        source = self.context
        with source.catalog_view() as facts:
            if self.closed:
                raise ValueError('WORKER_SCOPE_UNAVAILABLE')
            functions = source.available_tools(facts)
            if selection is not None:
                functions = [f for f in functions if f.__name__ in selection]
            specs = {spec.name: spec for spec in self.registry.specs()}
            published = tuple(
                specs[f.__name__].with_function(f) if f.__name__ in specs else tool_spec(f)
                for f in functions
            )
            visible = {spec.name for spec in published}
            notes = source.describe_tools(facts, visible)
            snapshot = ToolSnapshot(
                owner=self,
                specs=published,
                skills=notes.skills,
                catalog=notes.catalog,
                binding=self.binding,
                environment=notes.environment,
                hooks=self.hooks,
                registrations=MappingProxyType(self.registry.identities(visible)),
                run_id=self.run_id,
            )
            if publish and self.run_id is not None:
                self.step_id = snapshot.step_id
            return snapshot

    def eligible(self, snapshot: ToolSnapshot, facts: dict[str, object] | None) -> set[str]:
        """在目录锁内按原定义和注册身份复核，依赖失效只向使用它的工具传播。"""
        current = {fn.__name__: fn for fn in self.context.available_tools(facts)}
        identities = self.registry.identities(current.keys())
        valid = {
            spec.name for spec in snapshot.specs
            if current.get(spec.name) is spec.function
            and identities.get(spec.name) is snapshot.registrations.get(spec.name)
        }
        # 一组工具可能相互依赖。只剔除依赖已缺失的项，直到没有新的缺口。
        while True:
            removed = {
                spec.name for spec in snapshot.specs
                if spec.name in valid and not valid.issuperset(spec.requires_tools)
            }
            if not removed:
                return valid
            valid.difference_update(removed)

    def busy(self, names: Collection[str]) -> bool:
        '''在更新绑定前核对在途调用。例如 scope.busy({'view_image'})。'''
        with self._lock:
            return any(self._inflight_tools.get(name) for name in names)

    def restrict(
        self,
        allowed: Collection[str],
        transform: Callable[[Callable], Callable] | None,
    ) -> None:
        '''在新旧定义上同时落实上限。例如 scope.restrict({'skill'}, None)。'''
        with self._lock:
            self.registry.restrict(allowed, transform)
            permitted = frozenset(allowed)
            self._remote_allowed = (
                permitted if self._remote_allowed is None else self._remote_allowed & permitted
            )
            if transform is not None:
                self._remote_transforms += (transform,)

    def register_tools(self, functions: Sequence[ToolSpec | Callable]) -> Callable[[], None]:
        '''发布私有工具。例如 remove = scope.register_tools([echo])，随后 remove() 撤销。'''
        with self._lock:
            if self.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            dispose = register_group(self.registry, functions, self.extensions)

        def remove() -> None:
            '''只撤销本次注册。例如插件卸载时调用 remove()。'''
            with self._lock:
                dispose()

        return remove

    def replace_tool_set(self, old: Sequence[ToolSpec], new: Sequence[ToolSpec]) -> None:
        '''在快照之间原子更新一组会话工具。示例：state.replace_tool_set(previous, selected)。'''
        with self._lock:
            if self.closed and new:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            if self._remote_allowed is not None:
                new = tuple(spec for spec in new if spec.name in self._remote_allowed)
            for function in self.extensions.tools([spec.function for spec in new]):
                tool_spec(function).model_schema()
            self.registry.replace_owned(old, new, self._remote_transforms)

    def add_batch_hook(
        self,
        tool_ids: Collection[str],
        prepare: BatchHandler,
    ) -> Callable[[], None]:
        """按可信定义 ID 注册处理器。例如 add_batch_hook({'host.echo'}, prepare)。"""
        hook = BatchHook(frozenset(tool_ids), prepare)

        def renew_targets() -> None:
            """准备条件有变，旧调用不能绕过新处理器，也不能借用已撤下的处理器。"""
            self.registry.renew([
                spec.name for spec in self.registry.specs() if spec.id in hook.tool_ids
            ])

        with self._lock:
            if self.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            self.hooks += (hook,)
            renew_targets()

        def remove() -> None:
            """仅卸载本次注册；已准入批次仍持有原处理器。"""
            with self._lock:
                if hook in self.hooks:
                    self.hooks = tuple(item for item in self.hooks if item is not hook)
                    renew_targets()

        return remove

    @contextmanager
    def batch_resource(self, resource: AbstractContextManager[T]) -> Iterator[T]:
        """区分准备失败和执行后的清理失败。例如已完成的写入继续按原调用号送达。"""
        value = resource.__enter__()
        try:
            yield value
        finally:
            try:
                resource.__exit__(*sys.exc_info())
            except Exception as error:
                # 保留原结果，隔离清理状态未知的作用域，其他 Worker 继续派发。
                with self._lock:
                    self.closed = True
                    self._cleanup_error = error
                record(
                    'tool.cleanup_failed',
                    component='tool',
                    level='ERROR',
                    reason='批次资源清理待核实',
                    worker_id=self.worker_id,
                    error_type=type(error).__name__,
                )
