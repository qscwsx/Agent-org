'''OpenAI Responses 协议转换，使用无状态历史重放并保留加密推理项。'''

from copy import deepcopy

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


class ResponsesProtocol:
    """Responses 编解码；示例：ResponsesProtocol(route).request(...)。"""

    resource = 'responses'

    def __init__(self, identity: str) -> None:
        """每次请求单独保存工具索引和已输出文本状态。"""
        self.identity = identity
        self.calls: dict[int, JsonObject] = {}
        self.text_seen: set[int] = set()
        self.argument_seen: set[int] = set()
        self.reasoning_seen: set[int] = set()

    def request(
        self,
        model: str,
        messages: list[JsonObject],
        tools: list[JsonObject],
        max_tokens: int | None,
        stream: bool,
    ) -> JsonObject:
        """把工具调用和回传转为独立 input 项，原生推理项按原顺序重放。"""
        items: list[JsonObject] = []
        for message in messages:
            role = message['role']
            if role == 'tool':
                items.append(
                    {
                        'type': 'function_call_output',
                        'call_id': message['tool_call_id'],
                        'output': message['content'],
                    }
                )
                continue
            native = replay(message, self.identity) if role == 'assistant' else None
            if native is not None:
                items.extend(deepcopy(native))
                continue
            content = message.get('content')
            if content:
                if isinstance(content, str):
                    parts = [
                        {
                            'type': 'output_text' if role == 'assistant' else 'input_text',
                            'text': content,
                        }
                    ]
                else:
                    parts = [
                        {'type': 'input_image', 'image_url': part['image_url']['url']}
                        if part['type'] == 'image_url'
                        else {'type': 'input_text', 'text': part['text']}
                        for part in content
                    ]
                items.append({'role': role, 'content': parts})
            for call in message.get('tool_calls', []):
                items.append(
                    {
                        'type': 'function_call',
                        'call_id': call['id'],
                        'name': call['function']['name'],
                        'arguments': call['function']['arguments'],
                    }
                )
        body: JsonObject = {
            'model': model,
            'stream': stream,
            'input': items,
            'store': False,
            'include': ['reasoning.encrypted_content'],
        }
        if max_tokens is not None:
            body['max_output_tokens'] = max_tokens
        if tools:
            body['tools'] = [
                {'type': 'function', **tool['function'], 'strict': False} for tool in tools
            ]
        return body

    def parse(self, response: JsonObject) -> AssistantMessage:
        """提取完整输出并保存原生 output，以便工具回传后继续推理。"""
        output = response.get('output', [])
        calls = [
            {'id': item['call_id'], 'name': item['name'], 'arguments': item['arguments']}
            for item in output
            if item['type'] == 'function_call'
        ]
        content = ''.join(
            part.get('text', part.get('refusal', ''))
            for item in output
            if item['type'] == 'message'
            for part in item.get('content', [])
        )
        reasoning = ''.join(
            part.get('text', '')
            for item in output
            if item['type'] == 'reasoning'
            for part in item.get('summary', [])
        )
        finish = (
            ('tool_calls' if calls else 'stop')
            if response.get('status') == 'completed'
            else 'length'
        )
        return assistant(content, reasoning, calls, finish, native_record(self.identity, output))

    def event(self, value: JsonObject) -> list[Chunk]:
        """处理文本、工具参数与最终 usage；截断/失败不会伪装成成功结束。"""
        kind = value.get('type', '')
        index = value.get('output_index', 0)
        if kind == 'response.output_item.added':
            item = value['item']
            if item['type'] == 'function_call':
                self.calls[index] = item
                return [
                    chunk(tool=ToolDelta(index, item['call_id'], FunctionDelta(item['name'], '')))
                ]
        elif kind in {'response.output_text.delta', 'response.refusal.delta'}:
            self.text_seen.add(index)
            return [chunk(text=value['delta'])]
        elif kind == 'response.reasoning_summary_text.delta':
            self.reasoning_seen.add(index)
            return [chunk(thinking=value['delta'])]
        elif kind == 'response.function_call_arguments.delta':
            self.argument_seen.add(index)
            return [chunk(tool=ToolDelta(index, function=FunctionDelta(arguments=value['delta'])))]
        elif kind == 'response.output_item.done':
            item = value['item']
            if item['type'] == 'function_call' and index not in self.argument_seen:
                self.calls[index] = item
                return [
                    chunk(
                        tool=ToolDelta(
                            index, item['call_id'], FunctionDelta(item['name'], item['arguments'])
                        )
                    )
                ]
            if item['type'] == 'message' and index not in self.text_seen:
                return [
                    chunk(
                        text=''.join(
                            part.get('text', part.get('refusal', ''))
                            for part in item.get('content', [])
                        )
                    )
                ]
            if item['type'] == 'reasoning' and index not in self.reasoning_seen:
                return [
                    chunk(
                        thinking=''.join(part.get('text', '') for part in item.get('summary', []))
                    )
                ]
        elif kind in {'response.completed', 'response.incomplete'}:
            response = value['response']
            message = self.parse(response)
            usage = response.get('usage') or {}
            normalized = {
                'prompt_tokens': usage.get('input_tokens', 0),
                'completion_tokens': usage.get('output_tokens', 0),
                'prompt_tokens_details': usage.get('input_tokens_details', {}),
            }
            return [
                chunk(finish=message.finish_reason, usage=normalized, native=message.provider_data)
            ]
        elif kind in {'error', 'response.failed'}:
            raise ValueError('Responses 流返回错误，响应未完成')
        return []
