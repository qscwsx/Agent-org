'''HTTP 与 SSE 传输：只处理网络、边界和错误，不解释厂商消息。'''

from collections.abc import AsyncIterator
import json

import httpx
import openai

from .common import JsonObject


def raise_status(response: httpx.Response) -> None:
    """复用现有模型错误分类；上游错误正文不直接显示，防止回显凭据。"""
    if response.is_success:
        return
    message = f'模型接口请求失败（HTTP {response.status_code}）'
    if response.status_code == 401:
        error = openai.AuthenticationError
    elif response.status_code == 429:
        error = openai.RateLimitError
    elif response.status_code >= 500:
        error = openai.InternalServerError
    else:
        error = openai.APIStatusError
    raise error(message, response=response, body=None)


async def sse_events(response: httpx.Response) -> AsyncIterator[JsonObject]:
    """按空行组装 SSE data，兼容注释心跳与多行 JSON；示例：async for event in sse_events(r)。"""
    lines: list[str] = []
    size = 0
    async for line in response.aiter_lines():
        if line.startswith('data:'):
            data = line[5:].lstrip(' ')
            size += len(data)
            if size > 16 * 1024 * 1024:
                raise ValueError('模型流事件超过大小限制')
            lines.append(data)
        elif line == '' and lines:
            value = '\n'.join(lines)
            lines.clear()
            size = 0
            if value == '[DONE]':
                return
            event = json.loads(value)
            if not isinstance(event, dict):
                raise ValueError('模型流返回了无效事件')
            yield event
    if lines and '\n'.join(lines) != '[DONE]':
        event = json.loads('\n'.join(lines))
        if not isinstance(event, dict):
            raise ValueError('模型流返回了无效事件')
        yield event
