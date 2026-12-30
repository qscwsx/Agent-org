'''管理每个 Worker 的工具定义、调用资格与在途登记。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from threading import Condition, RLock
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4
import sys

from .log import record
from .capabilities.tools.adapter import ToolAdapter
from .worker_dispatch import BatchHandler, BatchHook
from .capabilities.tools.contracts import SkillSpec, ToolSpec, check_tool_fields, tool_spec
from .worker_dispatch import ToolExtensions
from .capabilities.tools.registry import ToolNamespace
from .capabilities.tools.snapshot import ToolSnapshot

if TYPE_CHECKING:
    from .runtime import WorkerRuntime

T = TypeVar('T')


@dataclass(frozen=True, eq=False)
class SandboxHook:
    """仅用对象身份标识本代挂载。准备批次时由作用域持有方取得当前后端。"""


def _matches(hook: BatchHook | SandboxHook, spec: ToolSpec) -> bool:
    """入口匹配与重绑时的快照撤销使用同一判断。"""
    if isinstance(hook, SandboxHook):
        return bool(
            getattr(spec.function, 'uses_binding_reader', False)
            or getattr(spec.function, 'requires_sandbox', False)
        )
    return spec.id in hook.tool_ids


@dataclass(frozen=True)
class ToolNotes:
    """运行时已加载的技能和可见目录。"""

    skills: tuple[SkillSpec, ...]
    catalog: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class WorkerSnapshot(ToolSnapshot):
    """在通用工具定义之外保留本步的登记身份和说明，不持有绑定或凭证。"""

    skills: tuple[SkillSpec, ...]
    catalog: tuple[tuple[str, str], ...]
    registrations: Mapping[str, object] = field(repr=False)
    run_id: str | None
    step_id: str = field(default_factory=lambda: uuid4().hex)

    def instructions(self, *, strict: bool = False, environment: str = '') -> str:
        """按发布字段渲染说明。strict 默认关闭，environment 默认为空。

        例如 snapshot.instructions(strict=True) 返回按严格格式渲染的工具示例。
        """
        return tool_instructions(self, strict=strict, environment=environment)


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
        self.owner: object = object()
        self.hooks: tuple[BatchHook | SandboxHook, ...] = ()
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
    ) -> WorkerSnapshot:
        """选取已启用的工具，使用本次注册身份和当前回合生成 Worker 快照。

        selection 默认为全部，传入空集合表示不发布。关键字 publish 默认为 True，
        回合内会切换步骤。已关闭的作用域拒绝发布。试算示例 scope.snapshot(publish=False)
        返回候选目录，不占用当前步骤。
        """
        with self._lock, self.registry.domain.lock:
            if self.closed:
                raise ValueError('WORKER_SCOPE_UNAVAILABLE')
            specs = {spec.name: spec for spec in self.registry.specs()}
            enabled = [
                specs[fn.__name__].with_function(fn) if fn.__name__ in specs else tool_spec(fn)
                for fn in self.context.available_tools()
            ]
            published = ToolAdapter.select(enabled, selection)
            notes = self.context.describe_tools()
            names = {spec.name for spec in published}
            snapshot = WorkerSnapshot(
                owner=self.owner,
                specs=published,
                skills=notes.skills,
                catalog=notes.catalog,
                registrations=MappingProxyType(self.registry.identities(names)),
                run_id=self.run_id,
            )
            if publish and self.run_id is not None:
                self.step_id = snapshot.step_id
            return snapshot

    def current_step(self, snapshot: WorkerSnapshot) -> bool:
        """回合内只接受当前步骤，直接调用必须保持在回合外。"""
        return (
            self.run_id == snapshot.run_id
            and (self.run_id is None or self.step_id == snapshot.step_id)
        )

    @contextmanager
    def batch(
        self, snapshot: WorkerSnapshot, nonempty: bool,
    ) -> Iterator[tuple[BatchHook | SandboxHook, ...]]:
        """登记在途批次，同一步骤只允许准备一次非空批次，退出后唤醒回收方。

        snapshot 为调用来源，nonempty 指明是否占用本步机会。
        例如 with scope.batch(snapshot, bool(calls)) as hooks 可取得候选处理器。
        """
        with self._lock:
            if nonempty and self.run_id is not None and self.current_step(snapshot):
                if self._prepared_step == snapshot.step_id:
                    raise RuntimeError('TOOL_BATCH_ALREADY_SETTLED')
                self._prepared_step = snapshot.step_id
            self._batches += 1
            hooks = self.hooks
        try:
            yield hooks
        finally:
            with self._drained:
                self._batches -= 1
                self._drained.notify_all()

    @contextmanager
    def admit(
        self, snapshot: WorkerSnapshot, name: str, stopped: Callable[[], bool],
    ) -> Iterator[bool]:
        """在锁内复核并登记，锁外执行，退出时归还登记。

        snapshot 是原快照，name 是目标名称，stopped 查询取消状态。
        例如 with scope.admit(snapshot, name, stopped) as ok，仅在 ok 时调用工具。
        """
        domain = self.registry.domain
        with self._lock, domain.lock:
            allowed = not stopped() and name in self._eligible(snapshot)
            if allowed:
                domain.inflight[name] += 1
                self._inflight_tools[name] = self._inflight_tools.get(name, 0) + 1
        try:
            yield allowed
        finally:
            if allowed:
                with self._lock, domain.lock:
                    self._inflight_tools[name] -= 1
                    domain.inflight[name] -= 1
                    if not domain.inflight[name]:
                        del domain.inflight[name]

    def hook_targets(
        self, snapshot: WorkerSnapshot, hook: BatchHook | SandboxHook,
    ) -> set[str]:
        """在锁内按定义 ID 和当前资格选取处理器的目标，返回值只用于本次准备。"""
        with self._lock, self.registry.domain.lock:
            if hook not in self.hooks:
                return set()
            valid = self._eligible(snapshot)
            return {
                spec.name for spec in snapshot.specs
                if spec.name in valid and _matches(hook, spec)
            }

    def _eligible(self, snapshot: WorkerSnapshot) -> set[str]:
        """在目录锁内按原定义和注册身份复核，依赖失效只向使用它的工具传播。"""
        if self.closed or not self.current_step(snapshot):
            return set()
        current = {fn.__name__: fn for fn in self.context.available_tools()}
        identities = self.registry.identities(current.keys())
        valid = {
            spec.name for spec in snapshot.specs
            if spec.name in identities
            and (current[spec.name] is spec.function or self.registry.wrapped(spec.name))
            and identities[spec.name] == snapshot.registrations.get(spec.name)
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
            specs = tuple(tool_spec(value) for value in functions)
            self.extensions.tools([spec.function for spec in self.registry.specs()])
            check_tool_fields(self.extensions.tools([spec.function for spec in specs]))
            dispose = self.registry.register(specs)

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
        return self.install_hook(BatchHook(frozenset(tool_ids), prepare))

    def install_hook(self, hook: BatchHook | SandboxHook) -> Callable[[], None]:
        """安装可信的 hook 并返回撤销函数。例如 remove = scope.install_hook(hook)。"""

        def renew_targets() -> None:
            """准备条件有变，旧调用不能绕过新处理器，也不能借用已撤下的处理器。"""
            self.registry.renew([
                spec.name for spec in self.registry.specs() if _matches(hook, spec)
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


def tool_instructions(
    snapshot: 'WorkerSnapshot', *, strict: bool = False, environment: str = '',
) -> str:
    '''以冻结的声明生成模型说明。例如 tool_instructions(snapshot, strict=True)。'''
    from .capabilities.tools.documentation import render_documentation

    schemas = {
        item['function']['name']: item['function']['parameters'] for item in snapshot.model_tools()
    }
    sections = ['## 本轮已启用的工具与 Skill']
    if environment:
        sections.append(environment)
    if strict:
        sections.append(
            '当前为严格参数模式。声明字段须列全。可空字段有非空默认值时，'
            '按字段说明填写默认值，null 表示明确指定空值。其余未使用的可选字段填 null。'
            '下列示例已转换为本轮格式。'
        )
    for spec in snapshot.specs:
        if spec.instructions:
            sections.append(f'### {spec.name}\n' + render_documentation(spec.instructions, schemas, strict=strict))
    if snapshot.catalog:
        sections.append('## 当前可加载 Skill 目录\n' + '\n'.join(f'- {name}：{description}' for name, description in snapshot.catalog))
    return '\n\n'.join(sections)
