'''定义宿主可信的批次前置接口；处理器只收到通过预校验的所属调用。'''
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from copy import deepcopy
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, TypeAlias

from ...context.messages import ToolCall, ToolMessage

if TYPE_CHECKING:
    from .contracts import ToolSpec

BoundCall: TypeAlias = Callable[[ToolCall], AbstractContextManager[object]]


@dataclass(frozen=True)
class BoundTarget:
    """将本次执行入口与最终回执的接收者配对，工具只能取得 context。

    例如 BoundTarget(invoke, save) 在业务函数和扩展完成之后由派发方调用 save(message)。
    """

    context: object
    complete: Callable[[ToolMessage], None]


def finish_call(message: ToolMessage, target: object) -> ToolMessage:
    """在写入台账和历史之前检查最终业务结果，避免一个错误结果中断整批调用。

    例如 finish_call(message, target) 将含 Path 的回执替换为同一调用号的失败消息。
    target 为当前执行入口，可以为空。此时工具可能已执行，不能自动重试。
    """
    try:
        json.dumps(message.content, allow_nan=False, sort_keys=True)
    except (TypeError, ValueError, RecursionError, OverflowError):
        message = ToolMessage(message.tool_call_id, {
            'success': False,
            'outcome': 'unknown',
            'error': {
                'code': 'INVALID_TOOL_RESULT',
                'message': '工具返回值无法编码为 JSON，操作可能已执行，请先核实。',
            },
        })
    if isinstance(target, BoundTarget):
        target.complete(message)
    return message


@dataclass(frozen=True, eq=False)
class CredentialHook:
    """独立适配器按原调用号准备可信后端的逐项入口。

    用 tool_ids 限定可信定义。
    prepare 接收已校验的调用、对应凭证和本步函数，返回批次上下文。进入后用其工厂创建
    单项上下文，退出时释放资源。调用示例见独立适配器。
    """

    tool_ids: frozenset[str]
    prepare: Callable[
        [Sequence[ToolCall], Mapping[str, str | None], Mapping[str, Callable]],
        AbstractContextManager[BoundCall],
    ]

    def matches(self, spec: ToolSpec) -> bool:
        """独立目录仅按可信 ID 匹配。"""
        return spec.id in self.tool_ids

    def for_calls(
        self, selected: Sequence[ToolCall], credentials: Mapping[str, str | None],
        functions: Mapping[str, Callable],
    ) -> AbstractContextManager[BoundCall]:
        """从发布快照 functions 中只选取匹配的函数，和凭证一起按原调用号配对。"""
        inputs = {call.id: credentials.get(call.id) for call in selected}
        entries = {call.id: functions[call.name] for call in selected}
        return self.prepare(deepcopy(selected), inputs, entries)


def preparation_failure() -> dict[str, object]:
    """返回独立的准备失败回执，避免把后端异常或凭证写回调用方。"""
    return {
        'success': False,
        'status': 'not_started',
        'error': {
            'code': 'BATCH_PREPARATION_FAILED',
            'message': '批次准备失败，调用未执行。',
            'issues': [],
        },
    }
