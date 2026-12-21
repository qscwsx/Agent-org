'''定义宿主可信的批次前置接口；处理器只收到通过预校验的所属调用。'''
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TypeAlias

from ...context.messages import ToolCall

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


@dataclass(frozen=True, eq=False)
class CredentialHook:
    """仅供绑定接入层安装，凭证按调用号传给此处理器，普通钩子只接收 BatchInput。"""

    tool_ids: frozenset[str]
    prepare: Callable[
        [BatchInput, Mapping[str, str | None]], AbstractContextManager[CallScope | None],
    ]
