'''调度工具批次内的并行调用与屏障，按输入顺序返回回执。'''

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from copy import deepcopy
import inspect

from ... import configuration
from ...context.messages import ToolCall, ToolMessage
from ...log import LogWriteError, observed, record
from .batch import CallScope
from .operation_contracts import internal_arguments, operation_schemas
from .scope import ToolScope
from .snapshot import ToolSnapshot


def diagnostic_arguments(call: ToolCall) -> dict[str, object] | str:
    '''为诊断日志遮蔽标准输入，原生调用仍按原值执行。例如 diagnostic_arguments(stdin_call)。'''
    if call.name != 'write_stdin':
        if isinstance(call.arguments, dict) and 'auth' in call.arguments:
            return {**call.arguments, 'auth': '[已省略凭证]'}
        return call.arguments
    if isinstance(call.arguments, str):
        return '[已省略未解析的输入]'
    return {**call.arguments, 'input': '[已省略输入正文]'}


def dispatch_batch(
    state: ToolScope,
    calls: Sequence[ToolCall],
    snapshot: ToolSnapshot,
    parallel: bool | None,
    functions: dict[str, Callable],
    failures: dict[str, dict | None],
    scopes: dict[str, list[CallScope]],
    stopped: Callable[[], bool],
    current_step: Callable[[], bool],
) -> list[ToolMessage]:
    """复核本代注册并执行，结果按原调用顺序配对。例如由 before_tool_batch 的 run 进入。"""
    has_barrier = any(
        getattr(functions.get(call.name), "scheduling_barrier", False)
        for call in calls
        if isinstance(call.name, str)
    )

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
        if not isinstance(call.name, str):
            return ToolMessage(
                call.id,
                {
                    'success': False,
                    'error': {'code': 'INVALID_ARGUMENT', 'message': 'Tool name must be a string'},
                },
            )
        # 宿主直接调用与模型调用共用校验逻辑，启用用途扩展时要求填写 purpose。
        if not isinstance(call.arguments, dict) and 'presentation.purpose' not in state.extensions:
            return ToolMessage(call.id, '工具格式错误')
        failure = failures[call.id]
        with state.context.catalog_view() as facts:
            current = {f.__name__: f for f in state.context.available_tools(facts)}
            if failure is None:
                # 此时只复核仍可调用。原快照上的参数检查已经在进入钩子之前完成。
                if (
                    stopped()
                    or not current_step()
                    or snapshot.binding is not state.binding
                    or current.get(call.name) is not registry.get(call.name)
                ):
                    return ToolMessage(
                        call.id,
                        {
                            'success': False,
                            'error': {
                                'code': 'TOOL_REVOKED',
                                'message': '该步骤的工具已撤销，调用未执行。',
                            },
                        },
                    )
                # 准入登记与撤权互斥。准备作用域及业务工具均在锁外执行。
                state._inflight_tools[call.name] = state._inflight_tools.get(call.name, 0) + 1
        if failure is not None:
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
        try:

            def invoke(current: ToolCall, selected: dict[str, Callable]) -> ToolMessage:
                """仅在当前调用作用域内执行。例如 invoke(current, selected)。"""
                return _execute_call(current, selected, state, snapshot.binding)

            execute = invoke
            policy = getattr(state.context, 'execution_policy', None)
            if policy is not None and getattr(policy, 'id', None) not in state.extensions:
                execute = lambda current, selected: policy.dispatch(
                    current, selected, invoke, cancelled=stopped()
                )
            with ExitStack() as scope:
                for enter in scopes.get(call.id, ()):
                    scope.enter_context(state.batch_resource(enter(deepcopy(call))))
                return state.extensions.dispatch(call, registry, execute, cancelled=stopped())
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
        finally:
            with state._lock:
                state._inflight_tools[call.name] -= 1

    if parallel is None or (parallel is True and has_barrier):
        # 只有连续且显式允许并发的工具可以重叠，屏障两侧的调用顺序保持不变。
        results: list[ToolMessage] = []
        block: list[ToolCall] = []

        def flush() -> None:
            """使用原始次序收集本段可并行的调用，遇屏障前结清。"""
            if not block:
                return
            with (
                ThreadPoolExecutor(max_workers=state.max_workers) as workers,
                ThreadPoolExecutor(max_workers=configuration.CONTROL_TOOL_WORKERS) as controls,
            ):
                futures = []
                for call in block:
                    function = functions.get(call.name)
                    operation = (
                        call.arguments.get("operation")
                        if isinstance(call.arguments, dict)
                        else None
                    )
                    control = (
                        getattr(function, 'control_tool', False)
                        or isinstance(operation, str)
                        and operation in getattr(function, "control_operations", ())
                    )
                    pool = controls if control else workers
                    futures.append(pool.submit(copy_context().run, dispatch, call, functions))
                results.extend(future.result() for future in futures)
            block.clear()

        for call in calls:
            function = functions.get(call.name) if isinstance(call.name, str) else None
            overlap = parallel is True or getattr(function, "parallel_safe", False)
            if overlap and not getattr(function, "scheduling_barrier", False):
                block.append(call)
            else:
                flush()
                results.append(dispatch(call, functions))
        flush()
        return results
    if not parallel or len(calls) < 2:
        return [dispatch(call, functions) for call in calls]
    with ThreadPoolExecutor(max_workers=state.max_workers) as executor:
        # 每项任务保留原始调用号，回执按提交次序收集。
        futures = [executor.submit(copy_context().run, dispatch, call, functions) for call in calls]
        return [future.result() for future in futures]


@observed("tool", "tool.dispatch")
def _execute_call(
    call: ToolCall,
    functions: dict[str, Callable],
    state: ToolScope,
    binding: object | None,
) -> ToolMessage:
    """调用可信函数并归一化错误。例如 _execute_call(call, functions, scope, binding)。"""
    record(
        "tool.input",
        component="tool",
        reason="记录工具调用与诊断参数",
        tool_call_id=call.id,
        name=call.name,
        arguments=diagnostic_arguments(call),
    )

    # 为当前工具调用构造带原始 ID 的结构化失败结果。
    def failure(code: str, message: str, *, uncertain: bool = False) -> ToolMessage:
        record(
            "tool.rejected",
            component="tool",
            level="ERROR",
            reason=message,
            code=code,
            tool_call_id=call.id,
            name=call.name,
        )
        return ToolMessage(
            tool_call_id=call.id,
            content={
                "success": False,
                "error": {"code": code, "message": message},
                **({"outcome": "unknown"} if uncertain else {}),
            },
        )

    if not isinstance(call.arguments, dict):
        record(
            "tool.invalid_arguments",
            component="tool",
            level="ERROR",
            reason="工具参数不是 JSON 对象，调用未执行",
            tool_call_id=call.id,
            name=call.name,
            arguments=diagnostic_arguments(call),
        )
        return ToolMessage(tool_call_id=call.id, content="工具格式错误")
    if not isinstance(call.name, str):
        return failure("INVALID_ARGUMENT", "Tool name must be a string")
    function = functions.get(call.name)
    if function is None:
        return failure("UNKNOWN_TOOL", f"Unknown tool: {call.name}")
    try:
        # Snapshot a mutable return value before a later call changes it.
        arguments = call.arguments
        if operation_schemas(function):
            arguments = internal_arguments(arguments)
            # Explicit wrapper parameters remain outside the internal payload.
            for name in inspect.signature(function).parameters:
                if name not in {'operation', 'arguments'} and name in arguments['arguments']:
                    arguments[name] = arguments['arguments'].pop(name)
        runtime = getattr(function, 'runtime_invoke', None)
        value = runtime(state.context, binding, arguments) if runtime else function(**arguments)
        content = deepcopy(value)
    except LogWriteError:
        raise
    except TimeoutError as error:
        record(
            "tool.exception",
            component="tool",
            level="ERROR",
            reason="工具调用超时",
            exception=error,
            tool_call_id=call.id,
        )
        return failure("TOOL_TIMEOUT", str(error), uncertain=True)
    except Exception as error:
        record(
            "tool.exception",
            component="tool",
            level="ERROR",
            reason="工具调用抛出异常",
            exception=error,
            tool_call_id=call.id,
        )
        return failure("TOOL_EXECUTION_ERROR", str(error), uncertain=True)
    # 能力来源是可信注册定义；工具输出中的同名字段不参与判断。
    capabilities = ('execution',) if getattr(function, 'execution_job', False) else ()
    return ToolMessage(tool_call_id=call.id, content=content, tool_capabilities=capabilities)
