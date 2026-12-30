"""按声明的并发能力和屏障调度调用，保持输入顺序。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import AbstractContextManager
from dataclasses import dataclass
from threading import RLock
from typing import TypeAlias

from .capabilities.tools.extensions import InputExtension

from . import configuration
from .context.messages import ToolCall, ToolMessage


CallScope: TypeAlias = Callable[[ToolCall], AbstractContextManager[None]]


@dataclass(frozen=True)
class BatchInput:
    '''处理器收到的独立批次视图。例如根据 batch.calls 固定本批写入条件。'''

    worker_id: str
    step_id: str
    batch_id: str
    calls: tuple[ToolCall, ...]
    cancelled: Callable[[], bool]
    run_id: str | None
    schemas: dict[str, dict]


BatchHandler: TypeAlias = Callable[[BatchInput], AbstractContextManager[CallScope | None]]


@dataclass(frozen=True, eq=False)
class BatchHook:
    '''按可信注册 ID 选择准备方法。例如 BatchHook(frozenset({'host.echo'}), prepare)。'''

    tool_ids: frozenset[str]
    prepare: BatchHandler


class ToolExtensions:
    """会话扩展及其执行顺序。使用 ToolExtensions().add(extension) 后可冻结配置。"""

    def __init__(self) -> None:
        self._items: tuple[InputExtension, ...] = ()
        self._lock: RLock = RLock()
        self._frozen: bool = False

    def freeze(self) -> None:
        """首次发布前固定扩展列表。"""
        with self._lock:
            self._frozen = True

    def __contains__(self, identifier: str) -> bool:
        return any(item.id == identifier for item in self._items)

    def add(self, extension: InputExtension) -> ToolExtensions:
        """仅登记一次扩展，拒绝重名。"""
        with self._lock:
            for item in self._items:
                if item is extension:
                    return self
                if item.id == extension.id:
                    raise ValueError('TOOL_EXTENSION_ID_COLLISION')
            if self._frozen:
                raise ValueError('TOOL_EXTENSIONS_ALREADY_PUBLISHED')
            self._items = (*self._items, extension)
        return self

    def tools(self, functions: Sequence[Callable]) -> list[Callable]:
        result = list(functions)
        for extension in self._items:
            result = extension.tools(result)
        return result

    def dispatch(
        self,
        call: ToolCall,
        functions: dict[str, Callable],
        execute: Callable[[ToolCall, dict[str, Callable]], ToolMessage],
        *,
        cancelled: bool = False,
    ) -> ToolMessage:
        """在上层组合扩展和最终执行。举例 dispatch(call, functions, execute)。"""
        items = self._items

        def invoke(index: int, current: ToolCall, entries: dict[str, Callable]) -> ToolMessage:
            if index == len(items):
                return execute(current, entries)
            item = items[index]
            if isinstance(item, InputExtension):
                updated, selected, metadata = item.extract(current, entries)

                def proceed() -> ToolMessage:
                    return invoke(index + 1, updated, selected)

                if metadata is not None and item.around is not None:
                    return item.around(metadata, proceed)
                return proceed()
            return item.dispatch(
                current,
                entries,
                lambda c, f: invoke(index + 1, c, f),
                cancelled=cancelled,
            )

        return invoke(0, call, functions)

    def rejected(
        self, call: ToolCall, functions: dict[str, Callable], result: ToolMessage
    ) -> ToolMessage:
        """扩展可以记录和补充错误，不能进入执行或改写调用归属。"""
        for extension in self._items:
            callback = getattr(extension, 'on_rejected', None)
            if callback is not None:
                replacement = callback(call, functions, result)
                if replacement is not None:
                    if (
                        not isinstance(replacement, ToolMessage)
                        or replacement.tool_call_id != call.id
                        or not isinstance(replacement.content, dict)
                        or replacement.content.get('success') is not False
                    ):
                        raise ValueError('TOOL_REJECTION_MUST_REMAIN_REJECTED')
                    result = replacement
        return result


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
