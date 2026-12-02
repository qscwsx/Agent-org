'''协议转换共用的数据结构；网络 JSON 为开放字段，统一在此保留动态字段。'''

from dataclasses import dataclass, field
from typing import Any

from ...context.messages import AssistantMessage, ToolCall
from ..base import ModelAdapter

# 供应商 JSON 扩展字段需要无损保留，不能用封闭类型丢弃签名或加密推理。
JsonObject = dict[str, Any]


@dataclass
class FunctionDelta:
    """统一工具增量；示例：FunctionDelta(name='read_file', arguments='{}')。"""

    name: str | None = None
    arguments: str | None = None


@dataclass
class ToolDelta:
    """按工具索引聚合参数，接口与现有循环一致。"""

    index: int
    id: str | None = None
    function: FunctionDelta | None = None


@dataclass
class Delta:
    """统一文本、推理和工具参数；示例：Delta(content='你好')。"""

    content: str | None = None
    reasoning_content: str | None = None
    tool_calls: list[ToolDelta] = field(default_factory=list)


@dataclass
class Choice:
    """统一终止原因，保留 length 等异常结束以阻止执行截断工具。"""

    delta: Delta
    finish_reason: str | None = None


@dataclass
class Chunk:
    """模型流事件；provider_data 只用于重放，不进入展示文本。"""

    choices: list[Choice] = field(default_factory=list)
    usage: JsonObject | None = None
    provider_data: JsonObject | None = None


def chunk(
    *,
    text: str | None = None,
    thinking: str | None = None,
    tool: ToolDelta | None = None,
    finish: str | None = None,
    usage: JsonObject | None = None,
    native: JsonObject | None = None,
) -> Chunk:
    """构造规范化流事件；示例：chunk(text='hello')。"""
    return Chunk([Choice(Delta(text, thinking, [tool] if tool else []), finish)], usage, native)


def assistant(
    content: str,
    reasoning: str,
    calls: list[JsonObject],
    finish: str | None,
    native: JsonObject | None = None,
) -> AssistantMessage:
    """将完成消息转换为内部结构；非法工具参数保持原字符串，交由执行层拒绝。"""
    return AssistantMessage(
        content=content or None,
        reasoning_content=reasoning or None,
        tool_calls=[
            ToolCall(
                call['id'], call['name'], ModelAdapter._parse_tool_arguments(call['arguments'])
            )
            for call in calls
        ],
        finish_reason=finish,
        provider_data=native,
    )


def native_record(identity: str, content: list[JsonObject]) -> JsonObject:
    """将原生重放数据绑定到提供商、端点和模型，防止切换模型后误用签名。"""
    return {'identity': identity, 'content': content}


def replay(message: JsonObject, identity: str) -> list[JsonObject] | None:
    """仅重放同一条路由的原生数据；示例：replay(serialized_assistant, route)。"""
    record = message.get('_native')
    if isinstance(record, dict) and record.get('identity') == identity:
        return record['content']
    return None
