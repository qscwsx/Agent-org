"""为宿主组织作用域核验、批次准备及回执结算，具体工具由通用路由调用。"""
from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from uuid import uuid4

from .context.messages import ToolCall, ToolMessage
from .log import LogWriteError, record
from .runtime import WorkerRuntime
from .capabilities.tools.adapter import ToolAdapter, credentials_for
from .capabilities.tools.batch import (
    BoundCall, BoundTarget, finish_call, preparation_failure,
)
from .worker_dispatch import BatchInput, CallScope, dispatch_batch
from .tool_scope import SandboxHook, ToolScope, WorkerSnapshot
from .capabilities.tools.validation import copy_calls


# 只有可信后端处理器能提供执行入口。普通处理器的上下文返回值始终忽略。
PreparedScope = tuple[CallScope | BoundCall, bool]


class WorkerTools:
    """宿主共享的调用入口，负责将 Worker 作用域与独立工具路由组合。

    owns_scope 由宿主提供，按登记对象核对归属。通过 host.tools 访问，例如
    host.tools.snapshot(state=quote) 返回当前报价 Worker 的目录。
    """

    __slots__ = ('_owns_scope',)

    def __init__(self, owns_scope: Callable[[ToolScope], bool]) -> None:
        '''由宿主注入作用域归属检查。例如 WorkerTools(host.owns_scope)。'''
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
    ) -> WorkerSnapshot:
        """取得 Worker 快照，回合中发布会切换步骤。

        关键字 scope 和 state 须二选一，缺失或同时传入会抛出 TypeError。
        selection 默认为全部已启用的工具，传入空集合会清空本步选择。
        例如 host.tools.snapshot(scope=scope, selection=['skill']) 只发布 skill。
        """
        return self._resolve(scope, state).snapshot(selection)

    @contextmanager
    def before_tool_batch(
        self,
        tool_calls: Sequence[ToolCall],
        *,
        snapshot: WorkerSnapshot,
        scope: ToolScope | None = None,
        state: WorkerRuntime | None = None,
        parallel: bool | None = None,
        cancelled: Callable[[], bool] | None = None,
        invalid_ids: set[str] | None = None,
        auth: str | Mapping[str, str | None] | None = None,
    ) -> Iterator[Callable[[], list[ToolMessage]]]:
        """按原快照校验并准备批次，在上下文内调用一次派发函数。

        tool_calls 是按输入顺序排列的调用，编号须非空且批内唯一。snapshot 必须属于
        本次指定的 scope 或 state，两者必选其一。parallel 默认按工具声明调度，
        False 串行，True 允许跨普通工具并行。cancelled 可选，返回真时停止新准入。
        若传入 invalid_ids，派发完成后向其中追加实际因格式错误被拒绝的调用编号。
        未派发、取消、准备失败和后端拒绝均不计入。退出上下文时释放批次资源。
        auth 默认 None，单项可传凭证字符串，多项提供调用 ID 到凭证的映射。
        缺失时不借用挂载凭证。未声明内部凭证的工具不接收该字段。

        调用示例，回执列表与输入顺序一致，重复派发会抛出 RuntimeError。
        with adapter.before_tool_batch(calls, state=worker, snapshot=snap) as dispatch:
            results = dispatch()
        """
        active = self._resolve(scope, state)
        if snapshot.owner is not active.owner:
            raise ValueError('TOOL_SNAPSHOT_OWNER_MISMATCH')
        calls = copy_calls(tool_calls)
        functions = {spec.name: spec.function for spec in snapshot.specs}
        credentials = credentials_for(calls, functions, auth)
        schemas = snapshot.schemas()
        failures = {call.id: snapshot.validate(call) for call in calls}
        # 钩子准备失败也会写入 failures，先单独保留预校验拒绝的编号。
        format_ids = {key for key, failure in failures.items() if failure is not None}

        def stopped() -> bool:
            """准备和逐次准入均观察所属回合的取消状态。"""
            return active.closed or (cancelled is not None and cancelled())

        scopes: dict[str, list[PreparedScope]] = {}
        batch_id = uuid4().hex
        with active.batch(snapshot, bool(calls)) as hooks:
            with ExitStack() as resources:
                for hook in hooks:
                    if stopped():
                        break
                    targets = active.hook_targets(snapshot, hook)
                    selected = tuple(
                        call for call in calls
                        if failures[call.id] is None and call.name in targets
                    )
                    if not selected:
                        continue
                    try:
                        if isinstance(hook, SandboxHook):
                            with active._lock:
                                backend = active.context.sandbox_tools
                                if hook not in active.hooks or backend is None:
                                    raise ValueError('SANDBOX_BINDING_REVOKED')
                            resource = backend.before_tool_batch(
                                deepcopy(selected),
                                {call.id: credentials.get(call.id) for call in selected},
                                {call.id: functions[call.name] for call in selected},
                            )
                        else:
                            batch = BatchInput(
                                active.worker_id, snapshot.step_id, batch_id, deepcopy(selected),
                                stopped, snapshot.run_id,
                                {call.name: deepcopy(schemas[call.name]) for call in selected},
                            )
                            resource = hook.prepare(batch)
                        prepared = resources.enter_context(active.batch_resource(resource))
                    except Exception:
                        # 故障隔离在当前准备器，其他工具继续结算。
                        for call in selected:
                            failures[call.id] = preparation_failure()
                    else:
                        if prepared is not None:
                            for call in selected:
                                scopes.setdefault(call.id, []).append(
                                    (prepared, isinstance(hook, SandboxHook)),
                                )
                available = True

                def run() -> list[ToolMessage]:
                    """在本次准备资源有效时仅派发一次。"""
                    nonlocal available
                    if not available:
                        raise RuntimeError('TOOL_BATCH_ALREADY_SETTLED')
                    available = False
                    results = run_batch(
                        active, calls, snapshot, parallel, functions, failures,
                        scopes, stopped, credentials,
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

    def execute_tool_calls(
        self,
        tool_calls: Sequence[ToolCall],
        *,
        parallel: bool | None = None,
        snapshot: WorkerSnapshot | None = None,
        state: WorkerRuntime | None = None,
        scope: ToolScope | None = None,
        auth: str | Mapping[str, str | None] | None = None,
    ) -> list[ToolMessage]:
        """直接执行 tool_calls 并按原顺序返回回执。批内 ID 须非空且唯一。

        可选关键字 parallel 默认按声明并发，False 串行，True 仍保留屏障。
        snapshot 默认新建。state 和 scope 必须且只能提供一个，归属不符会拒绝。
        auth 默认为空，单项可传字符串，多项按调用 ID 指定。缺失时不补用挂载凭证。
        例如 host.tools.execute_tool_calls([call], state=state, auth=sid) 返回一条回执。
        """
        if snapshot is None:
            snapshot = self.snapshot(scope=scope, state=state)
        with self.before_tool_batch(
            tool_calls,
            snapshot=snapshot,
            scope=scope,
            state=state,
            parallel=parallel,
            auth=auth,
        ) as run:
            return run()


def run_batch(
    state: ToolScope,
    calls: Sequence[ToolCall],
    snapshot: WorkerSnapshot,
    parallel: bool | None,
    functions: dict[str, Callable],
    failures: dict[str, dict | None],
    scopes: dict[str, list[PreparedScope]],
    stopped: Callable[[], bool],
    credentials: Mapping[str, str | None],
) -> list[ToolMessage]:
    """按准备结果结算失败项，对其余调用逐一申请执行资格。"""
    def dispatch(call: ToolCall, registry: dict[str, Callable]) -> ToolMessage:
        """逐次核对撤权与取消，登记后在锁外进入工具作用域。"""
        if stopped():
            return ToolMessage(
                tool_call_id=call.id,
                content={
                    "success": False,
                    "status": "cancelled",
                    "error": {"code": "TASK_CANCELLED"},
                },
            )
        failure = failures[call.id]
        if failure is not None:
            # 未启用用途扩展的直接调用沿用原有格式反馈。
            if (not isinstance(call.arguments, dict)
                    and 'presentation.purpose' not in state.extensions):
                return ToolMessage(call.id, '工具格式错误')
            error = failure['error']
            record(
                'tool.rejected',
                component='tool',
                level='ERROR',
                reason=error['message'],
                stage='schema_validation',
                tool_call_id=call.id,
                name=call.name,
                code=error['code'],
                issues=error['issues'],
            )
            return state.extensions.rejected(call, registry, ToolMessage(call.id, failure))
        with state.admit(snapshot, call.name, stopped) as allowed:
            if not allowed:
                return ToolMessage(call.id, {
                    'success': False,
                    'error': {'code': 'TOOL_REVOKED', 'message': '该步骤的工具已撤销，调用未执行。'},
                })
            return execute_call(call, registry)

    def execute_call(call: ToolCall, registry: dict[str, Callable]) -> ToolMessage:
        """准入后只给原目标传递本次凭证，扩展和普通钩子看不到凭证。"""
        try:
            def invoke(current: ToolCall, selected: dict[str, Callable]) -> ToolMessage:
                """仅在当前调用作用域内执行。例如 invoke(current, selected)。"""
                if current.name != call.name or current.id != call.id:
                    raise ValueError('TOOL_EXTENSION_TARGET_CHANGED')
                result = ToolAdapter.route(
                    current, selected, context=inputs, auth=credentials.get(call.id),
                )
                try:
                    result.content = state.context.resolve_request(
                        registry[call.name], result.content,
                    )
                except LogWriteError:
                    raise
                except Exception as error:
                    # 远端传输失败不暴露底层异常文本。技能读取沿用本地可纠错提示。
                    reason = '调用未完成，请核对远端服务状态。'
                    if getattr(registry[call.name], 'loads_skills', False):
                        reason = str(error)
                    return ToolMessage(call.id, {
                        'success': False,
                        'error': {'code': 'TOOL_EXECUTION_ERROR', 'message': reason},
                        'outcome': 'unknown',
                    })
                return result

            execute = invoke
            policy = getattr(state.context, 'execution_policy', None)
            if policy is not None and getattr(policy, 'id', None) not in state.extensions:
                execute = lambda current, selected: policy.dispatch(
                    current, selected, invoke, cancelled=stopped()
                )
            with ExitStack() as scope:
                target = None
                for enter, provides_target in scopes.get(call.id, ()):
                    value = scope.enter_context(state.batch_resource(enter(deepcopy(call))))
                    if provides_target and value is not None:
                        target = value
                context = target.context if isinstance(target, BoundTarget) else target
                inputs = state.context.tool_context(registry[call.name], context)

                message = state.extensions.dispatch(call, registry, execute, cancelled=stopped())
                return finish_call(message, target)
        except LogWriteError:
            raise
        except Exception:
            return ToolMessage(
                call.id,
                {
                    'success': False,
                    'error': {
                        'code': 'TOOL_EXECUTION_ERROR',
                        'message': '调用作用域已失效或执行未正常完成。',
                    },
                    'outcome': 'unknown',
                },
            )

    return dispatch_batch(calls, functions, dispatch, parallel, state.max_workers)
