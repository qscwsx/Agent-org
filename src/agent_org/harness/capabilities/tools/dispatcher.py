"""按声明的并发能力和屏障调度调用，保持输入顺序。"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from ... import configuration
from ...context.messages import ToolCall, ToolMessage


def dispatch_batch(
    calls: Sequence[ToolCall],
    functions: dict[str, Callable],
    dispatch: Callable[[ToolCall, dict[str, Callable]], ToolMessage],
    parallel: bool | None,
    max_workers: int,
) -> list[ToolMessage]:
    """按顺序结算一批调用。例如 dispatch_batch(calls, functions, run, None, 4)。

    calls 是有序输入，functions 提供可信的调度属性，dispatch 执行单项并返回回执。
    parallel 为 None 时遵循工具声明，False 时串行，True 时仍保留屏障。
    max_workers 是普通线程池上限。退出时等所有线程结算。
    """
    has_barrier = any(
        getattr(functions.get(call.name), "scheduling_barrier", False)
        for call in calls
        if isinstance(call.name, str)
    )

    if parallel is None or (parallel is True and has_barrier):
        # 只有连续且显式允许并发的工具可以重叠，屏障两侧的调用顺序保持不变。
        results: list[ToolMessage] = []
        block: list[ToolCall] = []

        def flush() -> None:
            """使用原始次序收集本段可并行的调用，遇屏障前结清。"""
            if not block:
                return
            with (
                ThreadPoolExecutor(max_workers=max_workers) as workers,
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
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        # 每项任务保留原始调用号，回执按提交次序收集。
        futures = [executor.submit(copy_context().run, dispatch, call, functions) for call in calls]
        return [future.result() for future in futures]
