'''定义会话上下文策略，核心流程只调用接口，具体压缩与检索由实现负责。'''
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from .history import MessageHistory

if TYPE_CHECKING:
    from ..model.base import ModelAdapter
    from ..worker_tools import WorkerTools
    from ..runtime import WorkerRuntime


@dataclass(frozen=True)
class ContextTurn:
    '''宿主传入的一轮上下文；策略不得从模型文本推导授权。

    示例：ContextTurn(history, adapter, cancel.is_set, state, on_event=emit)。
    segment_id 是调用方拥有的分段标识；核心不解释其业务含义。
    '''

    history: MessageHistory
    adapter: WorkerTools
    cancelled: Callable[[], bool]
    tool_state: WorkerRuntime
    previous_usage: Mapping[str, object] | None = None
    segment_id: str | None = None
    authorization: Mapping[str, object] | None = None
    on_event: Callable[[dict[str, object]], None] | None = None


class ContextPolicy(Protocol):
    '''上下文实现必须提供完整的请求、恢复与回合清理行为。

    示例：Session 持有 policy，在 with policy.turn(turn) 中将其传给 AgentLoop。
    prepare 返回请求视图，不得改写原始历史；中断抛出 InterruptedError。
    '''

    def turn(self, turn: ContextTurn) -> AbstractContextManager[None]:
        '''绑定本轮工具和事件，退出或初始化失败时撤销；示例：with policy.turn(turn)。'''
        ...

    def prepare(
        self,
        history: MessageHistory,
        *,
        model: ModelAdapter,
        previous_usage: Mapping[str, object] | None = None,
        cancelled: Callable[[], bool],
        force: bool = False,
    ) -> MessageHistory:
        '''准备请求历史；示例：policy.prepare(history, model=model, cancelled=cancel.is_set)。'''
        ...

    def remember_request(
        self, model: ModelAdapter, request: dict[str, object], history: MessageHistory,
    ) -> None:
        '''记录模型已接受的请求；示例：policy.remember_request(model, request, history)。'''
        ...

    def can_recover(self, error: Exception) -> bool:
        '''声明是否能处理该上下文错误；示例：policy.can_recover(error)。核心限制重试次数。'''
        ...


@dataclass(frozen=True)
class CompactionRequest:
    '''维护操作的可信输入，不模拟聊天回合；示例：policy.compact(CompactionRequest(history, cancelled))。'''

    history: MessageHistory
    cancelled: Callable[[], bool]
    previous_usage: Mapping[str, object] | None = None
    authorization: Mapping[str, object] | None = None
    facts: Mapping[str, object] | None = None
    on_event: Callable[[dict[str, object]], None] | None = None


@dataclass(frozen=True)
class CompactionResult:
    '''返回已提交的压缩结果或无可压缩内容；示例：CompactionResult('noop', 0, 0, 0)。'''

    status: Literal['completed', 'noop']
    before_tokens: int
    after_tokens: int
    archived_messages: int

    def __post_init__(self) -> None:
        '''拒绝无法发布到用户界面的结果；示例：负数估算或未知状态直接失败。'''
        if self.status not in {'completed', 'noop'} or any(
            type(value) is not int or value < 0
            for value in (self.before_tokens, self.after_tokens, self.archived_messages)
        ):
            raise ValueError('INVALID_COMPACTION_RESULT')


class CompactingContextPolicy(ContextPolicy, Protocol):
    '''声明手动能力的插件需要实现；示例：compact(request) 返回 CompactionResult。'''

    def compact(self, request: CompactionRequest) -> CompactionResult:
        '''在宿主持有会话执行权时压缩；无有效选区返回 noop，取消抛出 InterruptedError。'''
        ...
