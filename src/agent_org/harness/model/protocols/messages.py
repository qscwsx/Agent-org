'''Anthropic Messages 协议转换，保留 thinking 签名和工具调用的原生重放内容。'''

from copy import deepcopy
import json

from ...configuration import MESSAGES_MAX_OUTPUT_TOKENS
from ...context.messages import AssistantMessage
from .common import (
    Chunk,
    FunctionDelta,
    JsonObject,
    ToolDelta,
    assistant,
    chunk,
    native_record,
    replay,
)


def image_block(part: JsonObject) -> JsonObject:
    """转换图片字段；示例：image_url(data URL) 转为 image/source/base64。"""
    url = part['image_url']['url']
    if url.startswith('data:'):
        header, data = url.split(',', 1)
        return {
            'type': 'image',
            'source': {
                'type': 'base64',
                'media_type': header[5:].split(';')[0],
                'data': data,
            },
        }
    return {'type': 'image', 'source': {'type': 'url', 'url': url}}


class MessagesProtocol:
    """原生 Messages 编解码；每次请求创建实例，流状态不会跨请求共享。"""

    resource = 'messages'

    def __init__(
        self, identity: str, *, unsigned_thinking: bool = False, in_history_system: bool = False
    ) -> None:
        """unsigned_thinking 仅由支持该扩展的 DeepSeek 专用适配器开启。"""
        self.identity = identity
        self.unsigned_thinking = unsigned_thinking
        self.in_history_system = in_history_system
        self.blocks: dict[int, JsonObject] = {}
        self.arguments: dict[int, str] = {}
        self.usage: JsonObject = {}
        self.stop_reason: str | None = None
        self.message_sources: list[list[int]] = []

    def request(
        self,
        model: str,
        messages: list[JsonObject],
        tools: list[JsonObject],
        max_tokens: int | None,
        stream: bool,
    ) -> JsonObject:
        """转换消息及函数定义，连续工具结果合并为一个 user 消息。"""
        system: list[str] = []
        output: list[JsonObject] = []
        self.message_sources = []
        for source_index, message in enumerate(messages):
            role = message['role']
            if role == 'system':
                if output and self.in_history_system:
                    output.append(
                        {
                            'role': 'system',
                            'content': [
                                {'type': 'text', 'text': message.get('content') or ''},
                            ],
                        }
                    )
                    self.message_sources.append([source_index])
                else:
                    # 标准 Messages 仅提供顶层 system；保留独立文本块供送达回执恢复原文。
                    system.append(message.get('content') or '')
                continue
            if role == 'tool':
                role = 'user'
                parts = [
                    {
                        'type': 'tool_result',
                        'tool_use_id': message['tool_call_id'],
                        'content': message['content'],
                    }
                ]
            elif role == 'assistant':
                parts = replay(message, self.identity)
                if parts is None:
                    parts = []
                    if self.unsigned_thinking and message.get('reasoning_content'):
                        parts.append({'type': 'thinking', 'thinking': message['reasoning_content']})
                    if message.get('content'):
                        parts.append({'type': 'text', 'text': message['content']})
                    for call in message.get('tool_calls', []):
                        try:
                            arguments = json.loads(call['function']['arguments'])
                        except ValueError as exc:
                            raise ValueError(
                                '历史工具参数不是有效 JSON，无法重放到 Messages'
                            ) from exc
                        parts.append(
                            {
                                'type': 'tool_use',
                                'id': call['id'],
                                'name': call['function']['name'],
                                'input': arguments,
                            }
                        )
            else:
                content = message['content']
                parts = (
                    [{'type': 'text', 'text': content}]
                    if isinstance(content, str)
                    else [
                        image_block(part) if part['type'] == 'image_url' else deepcopy(part)
                        for part in content
                    ]
                )
            if not parts:
                continue
            if output and output[-1]['role'] == role:
                output[-1]['content'].extend(deepcopy(parts))
                self.message_sources[-1].append(source_index)
            else:
                output.append({'role': role, 'content': deepcopy(parts)})
                self.message_sources.append([source_index])
        body: JsonObject = {
            'model': model,
            'stream': stream,
            'messages': output,
            'max_tokens': max_tokens or MESSAGES_MAX_OUTPUT_TOKENS,
        }
        if system:
            body['system'] = [{'type': 'text', 'text': text} for text in system]
        if tools:
            body['tools'] = [
                {
                    'name': tool['function']['name'],
                    'description': tool['function'].get('description', ''),
                    'input_schema': tool['function']['parameters'],
                }
                for tool in tools
            ]
        return body

    @staticmethod
    def finish(reason: str | None) -> str | None:
        """转换完成原因，截断或拒绝保持非成功状态。"""
        return {
            'end_turn': 'stop',
            'stop_sequence': 'stop',
            'tool_use': 'tool_calls',
            'max_tokens': 'length',
            'refusal': 'content_filter',
        }.get(reason, reason)

    def parse(self, response: JsonObject) -> AssistantMessage:
        """从原生内容提取展示文本，完整保留签名块用于下轮请求。"""
        parts = response.get('content', [])
        calls = [
            {
                'id': part['id'],
                'name': part['name'],
                'arguments': json.dumps(part['input'], ensure_ascii=False),
            }
            for part in parts
            if part['type'] == 'tool_use'
        ]
        return assistant(
            ''.join(part['text'] for part in parts if part['type'] == 'text'),
            ''.join(part['thinking'] for part in parts if part['type'] == 'thinking'),
            calls,
            self.finish(response.get('stop_reason')),
            native_record(self.identity, parts),
        )

    def normalized_usage(self) -> JsonObject:
        """累计普通输入与缓存输入，供统一上下文统计使用。"""
        cache_read = self.usage.get('cache_read_input_tokens', 0)
        prompt = (
            self.usage.get('input_tokens', 0)
            + cache_read
            + self.usage.get('cache_creation_input_tokens', 0)
        )
        return {
            'prompt_tokens': prompt,
            'completion_tokens': self.usage.get('output_tokens', 0),
            'prompt_tokens_details': {'cached_tokens': cache_read},
        }

    def event(self, value: JsonObject) -> list[Chunk]:
        """消费 Messages SSE；仅 message_stop 发布可执行的完成状态。"""
        kind = value.get('type')
        if kind == 'message_start':
            self.usage.update(value['message'].get('usage') or {})
        elif kind == 'content_block_start':
            index = value['index']
            block = deepcopy(value['content_block'])
            self.blocks[index] = block
            if block['type'] == 'tool_use':
                initial = json.dumps(block['input']) if block.get('input') else ''
                self.arguments[index] = initial
                return [
                    chunk(tool=ToolDelta(index, block['id'], FunctionDelta(block['name'], initial)))
                ]
            if block['type'] == 'text' and block.get('text'):
                return [chunk(text=block['text'])]
            if block['type'] == 'thinking' and block.get('thinking'):
                return [chunk(thinking=block['thinking'])]
        elif kind == 'content_block_delta':
            index, delta = value['index'], value['delta']
            block = self.blocks[index]
            if delta['type'] == 'text_delta':
                block['text'] = block.get('text', '') + delta['text']
                return [chunk(text=delta['text'])]
            if delta['type'] == 'thinking_delta':
                block['thinking'] = block.get('thinking', '') + delta['thinking']
                return [chunk(thinking=delta['thinking'])]
            if delta['type'] == 'signature_delta':
                block['signature'] = block.get('signature', '') + delta['signature']
            if delta['type'] == 'input_json_delta':
                self.arguments[index] += delta['partial_json']
                return [
                    chunk(
                        tool=ToolDelta(
                            index, function=FunctionDelta(arguments=delta['partial_json'])
                        )
                    )
                ]
        elif kind == 'content_block_stop':
            index = value['index']
            if index in self.arguments:
                raw = self.arguments[index] or '{}'
                try:
                    self.blocks[index]['input'] = json.loads(raw)
                except ValueError:
                    # 参数增量已交给执行层，保留非法原文用于错误诊断，不伪造有效参数。
                    self.blocks[index]['input'] = raw
                if not self.arguments[index]:
                    return [chunk(tool=ToolDelta(index, function=FunctionDelta(arguments='{}')))]
        elif kind == 'message_delta':
            self.stop_reason = value.get('delta', {}).get('stop_reason')
            self.usage.update(value.get('usage') or {})
        elif kind == 'message_stop':
            return [
                chunk(
                    finish=self.finish(self.stop_reason),
                    usage=self.normalized_usage(),
                    native=native_record(
                        self.identity, [self.blocks[i] for i in sorted(self.blocks)]
                    ),
                )
            ]
        elif kind == 'error':
            raise ValueError('Messages 流返回错误，响应未完成')
        return []
