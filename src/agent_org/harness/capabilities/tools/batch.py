'''定义宿主可信的批次前置接口；处理器只收到通过预校验的所属调用。'''
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from copy import deepcopy
from dataclasses import dataclass
from typing import TypeAlias

from ...context.messages import ToolCall

CallScope: TypeAlias = Callable[[ToolCall], AbstractContextManager[None]]
BoundCall: TypeAlias = Callable[[ToolCall], AbstractContextManager[object]]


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


@dataclass(frozen=True, eq=False)
class CredentialHook:
    """可信后端按原调用号准备逐项入口，普通钩子仍只接收 BatchInput。

    tool_ids 限定可信定义，prepare 接收已校验的调用和对应凭证，返回批次上下文。
    进入后用其工厂创建单项上下文，退出时释放资源。调用示例见独立适配器。
    """

    tool_ids: frozenset[str]
    prepare: Callable[
        [Sequence[ToolCall], Mapping[str, str | None]], AbstractContextManager[BoundCall],
    ]

    def for_calls(
        self, selected: Sequence[ToolCall], credentials: Mapping[str, str | None],
    ) -> AbstractContextManager[BoundCall]:
        """只复制已匹配的调用及其各自的凭证，不转交同批其他工具的输入。"""
        inputs = {call.id: credentials.get(call.id) for call in selected}
        return self.prepare(deepcopy(selected), inputs)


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
