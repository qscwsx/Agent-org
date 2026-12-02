'''定义统一角色消息、工具调用和持久化的协议重放元数据。'''
from __future__ import annotations

from abc import ABC
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from .history import MessageHistory


class Message(ABC):
    role: ClassVar[str]

    # 按左右顺序生成新的历史容器，保留原消息对象。
    def __add__(
        self,
        other: Message | MessageHistory,
    ) -> MessageHistory:
        from .history import MessageHistory

        if isinstance(other, Message):
            return MessageHistory([
                self,
                other,
            ])

        if isinstance(other, MessageHistory):
            return MessageHistory([
                self,
                *other.messages,
            ])

        return NotImplemented


@dataclass(slots=True)
class SystemMessage(Message):
    content: str

    role: ClassVar[str] = "system"


@dataclass(slots=True)
class UserMessage(Message):
    content: str
    attachments: list[dict[str, Any]] = field(default_factory=list)

    role: ClassVar[str] = "user"


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    # A raw string marks malformed arguments; executors must not run it.
    arguments: dict[str, Any] | str


@dataclass(slots=True)
class AssistantMessage(Message):
    content: str | None = None
    reasoning_content: str | None = None
    tool_calls: list[ToolCall] = field(
        default_factory=list
    )
    finish_reason: str | None = None
    # 仅供同一模型路由重放的原生内容（如思考签名），随历史保存但不作为展示文本。
    provider_data: dict[str, Any] | None = None

    role: ClassVar[str] = "assistant"

    # 判断本轮助手响应是否携带待执行工具调用。
    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


@dataclass(slots=True)
class ToolMessage(Message):
    tool_call_id: str
    content: Any
    # 宿主按注册定义写入，不能从工具返回内容推导。None 仅用于没有标记的旧记录。
    tool_capabilities: tuple[str, ...] | None = None

    role: ClassVar[str] = "tool"


def message_record(message: Message) -> dict[str, object]:
    '''生成 JSONL 和检查点共用的记录；示例：message_record(ToolMessage('id', '结果'))。

    旧消息未声明能力时不写入新字段；空能力列表与未知能力具有不同含义。
    '''
    record = {'role': message.role, **asdict(message)}
    if isinstance(message, ToolMessage) and message.tool_capabilities is None:
        record.pop('tool_capabilities')
    return record
