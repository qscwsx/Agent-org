'''按可信作用域发布工具、校验批次并将执行结果定向返回原调用方。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from uuid import uuid4

from ...context.messages import ToolCall, ToolMessage
from ...runtime import WorkerRuntime
from .batch import BatchInput, CallScope
from .dispatcher import dispatch_batch
from .scope import ToolScope
from .snapshot import ToolSnapshot
from .validation import RUNTIME_FIELDS, validate_call

# 保持已有类型导入可用。运行时负责会话资源，工具作用域只保存调用约束。
WorkerToolState = WorkerRuntime


class ToolAdapter:
    '''共享工具调用入口。例如 host.tools.snapshot(state=quote) 取得报价工具快照。'''

    __slots__ = ('_owns_scope',)

    def __init__(self, owns_scope: Callable[[ToolScope], bool]) -> None:
        '''由能力管理器注入作用域归属检查。例如 ToolAdapter(host.owns_scope)。'''
        self._owns_scope: Callable[[ToolScope], bool] = owns_scope

    def worker_state(self, state: WorkerRuntime | ToolScope | None) -> WorkerRuntime:
        '''核实作用域与当前运行域的一致性。例如 adapter.worker_state(scope)。'''
        if isinstance(state, ToolScope):
            if state.context.scope is not state:
                raise ValueError('WORKER_SCOPE_MISMATCH')
            state = state.context
        if (
            state is None
            or state.engine is not self
            or state.scope.context is not state
            or not self._owns_scope(state.scope)
        ):
            raise ValueError('WORKER_SCOPE_MISMATCH')
        return state

    def _resolve(
        self,
        scope: ToolScope | None,
        state: WorkerRuntime | None,
    ) -> ToolScope:
        '''只接受一种显式来源。例如 _resolve(scope, None) 返回核实过的作用域。'''
        if (scope is None) == (state is None):
            raise TypeError('请仅指定 scope 或 state 中的一项')
        return self.worker_state(scope if scope is not None else state).scope

    def snapshot(
        self,
        *,
        scope: ToolScope | None = None,
        state: WorkerRuntime | None = None,
        selection: Collection[str] | None = None,
    ) -> ToolSnapshot:
        '''冻结当前步骤的接口。例如 adapter.snapshot(scope=scope, selection=['skill'])。'''
        return self._resolve(scope, state).snapshot(selection)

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
        """按原快照校验并准备批次，在上下文内调用一次派发函数。

        tool_calls 是按输入顺序排列的调用，编号须非空且批内唯一。snapshot 必须属于
        本次指定的 scope 或 state，两者必选其一。parallel 默认按工具声明调度，
        False 串行，True 允许跨普通工具并行。cancelled 可选，返回真时停止新准入。
        若传入 invalid_ids，派发完成后向其中追加实际因格式错误被拒绝的调用编号。
        未派发、取消、准备失败和后端拒绝均不计入。退出上下文时释放批次资源。

        调用示例，回执列表与输入顺序一致，重复派发会抛出 RuntimeError。
        with adapter.before_tool_batch(calls, state=worker, snapshot=snap) as dispatch:
            results = dispatch()
        """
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
        # 同一批次可能既有按名称读取的 Skill，又有必须说明用途的工具。
        # 按本步实际发布的扩展校验，避免给未声明 purpose 的工具强加必填字段。
        purpose_tools = {
            name for name, schema in schemas.items()
            if 'presentation.purpose' in schema.get('x-input-extensions', {})
        }
        failures = {
            call.id: validate_call(
                call,
                schemas.get(call.name),
                require_purpose=call.name in purpose_tools,
                reserved=RUNTIME_FIELDS,
            )
            for call in calls
            if isinstance(call.name, str)
        }
        # 钩子准备失败也会写入 failures，先单独保留预校验拒绝的编号。
        format_ids = {key for key, failure in failures.items() if failure is not None}

        def stopped() -> bool:
            """准备和逐次准入均观察所属回合的取消状态。"""
            return active.closed or (cancelled is not None and cancelled())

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
                    results = dispatch_batch(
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
                    # 取消可能发生在同批两项之间，按各自回执结算，保留已交付的格式错误。
                    if invalid_ids is not None and format_ids:
                        for result in results:
                            if result.tool_call_id not in format_ids:
                                continue
                            match result.content:
                                case {'error': {'code': 'TASK_CANCELLED'}}:
                                    continue
                            invalid_ids.add(result.tool_call_id)
                    return results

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
