'''按可信作用域发布工具、校验批次并将执行结果定向返回原调用方。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from ... import configuration
from ...context.messages import ToolCall, ToolMessage
from ...runtime import RuntimeHost, WorkerRuntime
from .batch import BatchInput, CallScope
from .contracts import ToolSpec
from .dispatcher import dispatch_batch
from .scope import ToolScope
from .snapshot import ToolSnapshot
from .validation import RUNTIME_FIELDS, validate_call

# 保持已有类型导入可用。运行时负责会话资源，工具作用域只保存调用约束。
WorkerToolState = WorkerRuntime


class ToolAdapter:
    '''共享工具调用入口。例如 adapter = ToolAdapter()，scope = adapter.open_scope('报价')。'''

    __slots__ = ('_runtime',)

    def __init__(
        self,
        skills_directory: str | Path | None = None,
        *,
        max_workers: int = configuration.PLUGIN_TOOL_WORKERS,
        functions: Sequence[Callable] | None = None,
    ) -> None:
        """加载公共目录一次。例如 ToolAdapter(functions=[echo])。"""
        self._runtime: RuntimeHost = RuntimeHost(self, skills_directory, functions, max_workers)

    @property
    def closed(self) -> bool:
        '''查询运行域的关闭状态。例如 if adapter.closed 时不再接受请求。'''
        return self._runtime.closed

    def open_scope(self, worker_id: str) -> ToolScope:
        '''打开独立工具作用域。例如 scope = adapter.open_scope('报价')。'''
        return self._runtime.open_worker(worker_id).scope

    def close_scope(self, scope: ToolScope) -> None:
        '''停接新批次并等待已准入调用退出。例如 adapter.close_scope(scope)。'''
        self._runtime.close_worker(scope.context)

    def open_worker(
        self,
        worker_id: str,
        *,
        runtime_services: object | None = None,
        sandbox_skill_tools: Mapping[str, Sequence[Callable]] | None = None,
    ) -> WorkerToolState:
        """创建稳定身份的会话作用域。例如 state = host.open_worker('quote-1')。"""
        return self._runtime.open_worker(
            worker_id,
            runtime_services=runtime_services,
            sandbox_skill_tools=sandbox_skill_tools,
        )

    def close_worker(self, state: WorkerRuntime) -> None:
        '''兼容会话接入。例如 adapter.close_worker(state) 回收对应运行时。'''
        self._runtime.close_worker(state)

    def worker_state(self, state: WorkerRuntime | ToolScope | None) -> WorkerRuntime:
        '''核实作用域与当前运行域的一致性。例如 adapter.worker_state(scope)。'''
        if isinstance(state, ToolScope):
            if state.context.scope is not state:
                raise ValueError('WORKER_SCOPE_MISMATCH')
            state = state.context
        return self._runtime.worker_state(state)

    def _resolve(
        self,
        scope: ToolScope | None,
        state: WorkerRuntime | None,
    ) -> ToolScope:
        '''只接受一种显式来源。例如 _resolve(scope, None) 返回核实过的作用域。'''
        if (scope is None) == (state is None):
            raise TypeError('请仅指定 scope 或 state 中的一项')
        return self.worker_state(scope if scope is not None else state).scope

    def register_tools(
        self,
        functions: Sequence[ToolSpec | Callable],
        *,
        scope: ToolScope,
    ) -> Callable[[], None]:
        '''整组发布。例如 remove = adapter.register_tools([echo], scope=scope)，随后 remove()。'''
        return self._resolve(scope, None).register_tools(functions)

    def replace_tool_set(
        self,
        old: Sequence[ToolSpec],
        new: Sequence[ToolSpec],
        *,
        scope: ToolScope,
    ) -> None:
        '''原子更新一个来源。例如 adapter.replace_tool_set(old, new, scope=scope)。'''
        self._resolve(scope, None).replace_tool_set(old, new)

    def snapshot(
        self,
        *,
        scope: ToolScope | None = None,
        state: WorkerRuntime | None = None,
        selection: Collection[str] | None = None,
    ) -> ToolSnapshot:
        '''冻结当前步骤的接口。例如 adapter.snapshot(scope=scope, selection=['skill'])。'''
        return self._resolve(scope, state).snapshot(selection)

    def request_cancel(self) -> None:
        '''停止整个运行域的派发。例如应用退出前调用 adapter.request_cancel()。'''
        self._runtime.request_cancel()

    def close(self) -> None:
        '''回收剩余作用域和公共目录。例如应用退出时调用 adapter.close()。'''
        self._runtime.close()

    @contextmanager
    def before_tool_batch(
        self,
        tool_calls: Sequence[ToolCall],
        *,
        snapshot: ToolSnapshot,
        scope: ToolScope | None = None,
        state: WorkerRuntime | None = None,
        parallel: bool | None = None,
        cancelled: Callable[[], bool] | None = None,
        invalid_ids: set[str] | None = None,
    ) -> Iterator[Callable[[], list[ToolMessage]]]:
        '''按原快照校验一次并准备批次。例如 with adapter.before_tool_batch(...) as run。
        invalid_ids 仅输出格式拒绝的编号，供模型纠错计数，撤权和后端拒绝单独处理。
        '''
        active = self._resolve(scope, state)
        if snapshot.owner is not active:
            raise ValueError('TOOL_SNAPSHOT_OWNER_MISMATCH')
        calls = tuple(deepcopy(call) for call in tool_calls)
        ids: set[str] = set()
        for call in calls:
            if (
                not isinstance(call, ToolCall)
                or not isinstance(call.id, str)
                or not call.id.strip()
            ):
                raise ValueError('Each tool call must have a non-empty ID')
            if call.id in ids:
                raise ValueError('Duplicate tool call ID: ' + call.id)
            ids.add(call.id)
        functions = {spec.name: spec.function for spec in snapshot.specs}
        schemas = snapshot.schemas()
        require_purpose = 'presentation.purpose' in active.extensions
        failures = {
            call.id: validate_call(
                call,
                schemas.get(call.name),
                require_purpose=require_purpose,
                reserved=RUNTIME_FIELDS,
            )
            for call in calls
            if isinstance(call.name, str)
        }
        if invalid_ids is not None:
            invalid_ids.update(key for key, failure in failures.items() if failure is not None)

        def stopped() -> bool:
            """准备和逐次准入均观察所属回合的取消状态。"""
            return self.closed or active.closed or (cancelled is not None and cancelled())

        def current_step() -> bool:
            """直接宿主批次和模型步骤各自固定所属代次，旧回合结束后停止准入。"""
            return (
                active.revision == snapshot.revision
                and active.run_id == snapshot.run_id
                and (active.run_id is None or active.step_id == snapshot.step_id)
            )

        scopes: dict[str, list[CallScope]] = {}
        definition_ids = {spec.name: spec.id for spec in snapshot.specs}
        batch_id = uuid4().hex
        with active._lock:
            if calls and snapshot.run_id is not None and current_step():
                if active._prepared_step == snapshot.step_id:
                    raise RuntimeError('TOOL_BATCH_ALREADY_SETTLED')
                active._prepared_step = snapshot.step_id
            active._batches += 1
        try:
            with ExitStack() as resources:
                for hook in snapshot.hooks:
                    if stopped():
                        break
                    with active.context.catalog_view() as facts:
                        if not current_step() or hook not in active.hooks:
                            break
                        current = {f.__name__: f for f in active.context.available_tools(facts)}
                        selected = tuple(
                            call
                            for call in calls
                            if isinstance(call.name, str)
                            and failures.get(call.id) is None
                            and definition_ids.get(call.name) in hook.tool_ids
                            and current.get(call.name) is functions[call.name]
                        )
                    if not selected:
                        continue
                    batch = BatchInput(
                        active.worker_id,
                        snapshot.step_id,
                        batch_id,
                        deepcopy(selected),
                        stopped,
                        snapshot.run_id,
                        {call.name: deepcopy(schemas[call.name]) for call in selected},
                    )
                    try:
                        prepared = resources.enter_context(
                            active.batch_resource(hook.prepare(batch))
                        )
                    except Exception:
                        for call in selected:
                            failures[call.id] = {
                                'success': False,
                                'status': 'not_started',
                                'error': {
                                    'code': 'BATCH_PREPARATION_FAILED',
                                    'message': '批次准备失败，调用未执行。',
                                    'issues': [],
                                },
                            }
                    else:
                        if prepared is not None:
                            for call in selected:
                                scopes.setdefault(call.id, []).append(prepared)
                available = True

                def run() -> list[ToolMessage]:
                    """在本次准备资源有效时仅派发一次。"""
                    nonlocal available
                    if not available:
                        raise RuntimeError('TOOL_BATCH_ALREADY_SETTLED')
                    available = False
                    return dispatch_batch(
                        active,
                        calls,
                        snapshot,
                        parallel,
                        functions,
                        failures,
                        scopes,
                        stopped,
                        current_step,
                    )

                try:
                    yield run
                finally:
                    available = False
        finally:
            with active._drained:
                active._batches -= 1
                active._drained.notify_all()

    def execute_tool_calls(
        self,
        tool_calls: Sequence[ToolCall],
        *,
        parallel: bool | None = None,
        snapshot: ToolSnapshot | None = None,
        state: WorkerRuntime | None = None,
        scope: ToolScope | None = None,
    ) -> list[ToolMessage]:
        '''直接调用也经过批次钩子。例如 adapter.execute_tool_calls(calls, scope=scope)。'''
        selected = self._resolve(scope, state)
        snapshot = snapshot or self.snapshot(scope=selected)
        with self.before_tool_batch(
            tool_calls,
            snapshot=snapshot,
            scope=selected,
            parallel=parallel,
        ) as run:
            return run()
