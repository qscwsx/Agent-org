'''OpenAI Chat Completions 协议转换，不附加 DeepSeek 或 GLM 特有参数。'''

from copy import deepcopy

from openai.types.chat import ChatCompletionChunk

from ...context.messages import AssistantMessage
from .common import JsonObject, assistant


class ChatProtocol:
    """通用 Chat 协议；示例：codec.request(model, messages, tools, max_tokens, True)。"""

    resource = 'chat/completions'

    def __init__(self, identity: str) -> None:
        """保存路由标识，接口与其他协议一致。"""
        self.identity = identity

    def request(
        self,
        model: str,
        messages: list[JsonObject],
        tools: list[JsonObject],
        max_tokens: int | None,
        stream: bool,
    ) -> JsonObject:
        """保留兼容消息与思考字段；移除仅供本地重放的元数据。"""
        body: JsonObject = {
            'model': model,
            'stream': stream,
            'messages': [
                {key: value for key, value in message.items() if key != '_native'}
                for message in deepcopy(messages)
            ],
        }
        if tools:
            body['tools'] = tools
        if max_tokens is not None:
            body['max_tokens'] = max_tokens
        if stream:
            body['stream_options'] = {'include_usage': True}
        return body

    def parse(self, response: JsonObject) -> AssistantMessage:
        """解析完整回复；示例：codec.parse(response.json())。"""
        choice = response['choices'][0]
        message = choice['message']
        calls = [
            {
                'id': call['id'],
                'name': call['function']['name'],
                'arguments': call['function']['arguments'],
            }
            for call in message.get('tool_calls', [])
        ]
        return assistant(
            message.get('content') or '',
            message.get('reasoning_content') or '',
            calls,
            choice.get('finish_reason'),
        )

    def event(self, value: JsonObject) -> list[ChatCompletionChunk]:
        """标准流事件由已安装 SDK 的数据类型校验。"""
        return [ChatCompletionChunk.model_validate(value)]
