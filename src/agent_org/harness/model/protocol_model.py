'''组合协议编解码和可取消传输的模型适配器，不依赖设置存储或 Web 接口。'''

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
import json
import hashlib
from typing import Any, Self

import httpx

from .. import configuration

from agent_org.harness.model_providers.config import (
    Protocol,
    protocol_url,
    validate_api_key,
    validate_base_url,
)
from agent_org.harness.log import register_secret
from .base import ModelAdapter
from .capabilities import ModelCapabilities
from .cancellable_stream import CancellableStream
from .screenshot_inputs import ScreenshotInputs
from .request_log import observe_request, record_request_failure
from .protocols.chat import ChatProtocol
from .protocols.messages import MessagesProtocol
from .protocols.responses import ResponsesProtocol
from .protocols.common import JsonObject
from .protocols.transport import raise_status, sse_events
from .protocols.receipts import delivery_receipt
from ..context.history import MessageHistory
from ..context.messages import AssistantMessage, Message, SystemMessage, ToolMessage, UserMessage
from ..capabilities.tools.schema import function_to_tool

Codec = ChatProtocol | MessagesProtocol | ResponsesProtocol
MessageInput = MessageHistory | Message | Sequence[Message | Mapping[str, Any]]


class ProtocolModel(ScreenshotInputs, ModelAdapter):
    """三个通用协议的运行时入口；示例：ProtocolModel(key, model, base_url=url, protocol=api)。"""

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str,
        protocol: Protocol,
        provider: str = 'custom',
        images: bool = False,
        context_window: int | None = None,
        default_max_tokens: int | None = configuration.MAX_OUTPUT_TOKENS,
        reasoning_effort: str | None = None,
        timeout: httpx.Timeout | float = configuration.REQUEST_TIMEOUT_SECONDS,
        async_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """注入已解析配置；测试可使用 httpx.MockTransport，不读取任何真实密钥。"""
        base_url = validate_base_url(base_url)
        self.model = model
        self.provider = provider
        self.protocol = protocol
        self.base_url = base_url
        self.api_key = validate_api_key(api_key)
        if self.api_key:
            register_secret(self.api_key)
        credential_scope = hashlib.sha256(self.api_key.encode()).hexdigest()
        self.identity = f'{provider}|{protocol}|{base_url.rstrip("/")}|{model}|{credential_scope}'
        self.capabilities = ModelCapabilities(protocol, images=images, screenshots=images)
        self.supports_user_images = images
        self.include_screenshots = images
        self.max_request_images = configuration.PROTOCOL_MAX_REQUEST_IMAGES
        self.screenshot_directory = None
        self.pdf_inputs_enabled = False
        self.context_window = context_window
        self.default_max_tokens = default_max_tokens
        self.reasoning_effort = reasoning_effort
        self.timeout = timeout
        self.async_transport = async_transport
        self.client = httpx.Client(base_url=base_url, timeout=timeout, follow_redirects=False)
        self.tools: list[JsonObject] = []

    def codec(self) -> Codec:
        """为一次调用创建独立编解码器，不将流状态存放到共享模型实例。"""
        return {
            'openai-completions': ChatProtocol,
            'openai-responses': ResponsesProtocol,
            'anthropic-messages': MessagesProtocol,
        }[self.protocol](self.identity)

    def headers(self) -> dict[str, str]:
        """根据协议生成认证头，HTTP 客户端禁止重定向以免泄漏凭据。"""
        headers = {'content-type': 'application/json'}
        if self.protocol == 'anthropic-messages':
            headers['anthropic-version'] = '2023-06-01'
            if self.api_key:
                headers['x-api-key'] = self.api_key
        elif self.api_key:
            headers['authorization'] = f'Bearer {self.api_key}'
        return headers

    def delivery_receipt(self, request: JsonObject) -> JsonObject:
        """业务回调读取统一回执，原始请求仍单独交给缓存快照。"""
        return delivery_receipt(request, self.protocol)

    def bind_tools(self, tools: Sequence[Callable[..., Any] | JsonObject]) -> Self:
        """绑定应用提供的函数工具；示例：model.bind_tools([read_file])。"""
        self.tools = [tool if isinstance(tool, dict) else function_to_tool(tool) for tool in tools]
        return self

    def bind_snapshot(self, definitions: list[JsonObject]) -> None:
        """使用本步骤已冻结的工具定义副本，例如 model.bind_snapshot(snapshot.model_tools())。"""
        self.tools = definitions

    def serialize_message(self, message: Message) -> JsonObject:
        """统一为中间消息，最终字段由各协议模块转换。"""
        if isinstance(message, UserMessage):
            return {'role': 'user', 'content': self.user_content(message)}
        if isinstance(message, SystemMessage):
            return {'role': 'system', 'content': message.content}
        if isinstance(message, ToolMessage):
            content = message.content
            return {
                'role': 'tool',
                'tool_call_id': message.tool_call_id,
                'content': content
                if isinstance(content, str)
                else json.dumps(content, ensure_ascii=False),
            }
        if isinstance(message, AssistantMessage):
            result: JsonObject = {'role': 'assistant', 'content': message.content}
            if message.reasoning_content is not None:
                result['reasoning_content'] = message.reasoning_content
            if message.tool_calls:
                result['tool_calls'] = [
                    {
                        'id': call.id,
                        'type': 'function',
                        'function': {
                            'name': call.name,
                            'arguments': self._serialize_tool_arguments(call.arguments),
                        },
                    }
                    for call in message.tool_calls
                ]
            if message.provider_data:
                result['_native'] = message.provider_data
            return result
        raise TypeError(f'不支持的消息类型：{type(message).__name__}')

    def prepare(
        self, messages: MessageInput, codec: Codec, *, stream: bool, max_tokens: int | None = None
    ) -> JsonObject:
        """只生成本轮请求视图，绝不修改历史图片和消息。"""
        if max_tokens is not None and (type(max_tokens) is not int or max_tokens <= 0):
            raise ValueError('max_tokens 必须是正整数')
        source = [messages] if isinstance(messages, Message) else messages
        normalized = [
            self.serialize_message(message) if isinstance(message, Message) else dict(message)
            for message in source
        ]
        normalized = self.project_screenshots(normalized)
        request = codec.request(
            self.model, normalized, self.tools, max_tokens or self.default_max_tokens, stream
        )
        if configuration.SAMPLING_TEMPERATURE is not None:
            request['temperature'] = configuration.SAMPLING_TEMPERATURE
        # 档位的合法性由模型目录校验，此处仅完成协议字段转换，不枚举厂商或模型。
        effort = self.reasoning_effort
        if effort and self.protocol == 'anthropic-messages':
            if effort in ('off', 'enabled'):
                request['thinking'] = {'type': 'disabled' if effort == 'off' else 'adaptive'}
            else:
                request['output_config'] = {'effort': effort}
        elif effort and effort != 'enabled':
            value = 'none' if effort == 'off' else effort
            if self.protocol == 'openai-responses':
                request['reasoning'] = {'effort': value}
            else:
                request['reasoning_effort'] = value
        return request

    async def prepare_body(self, body: JsonObject, client: httpx.AsyncClient) -> JsonObject:
        """专用附件传输扩展点；通用协议直接返回内联内容。"""
        return body

    async def recover_request(
        self,
        response: httpx.Response,
        body: JsonObject,
        client: httpx.AsyncClient,
        original: JsonObject,
    ) -> JsonObject | None:
        """专用文件失效恢复扩展点；默认不重试确定性错误。"""
        return None

    def stream(self, messages: MessageInput, *, max_tokens: int | None = None) -> CancellableStream:
        """统一返回可取消的流；连接、附件准备和读取均在同一可取消任务内。"""
        codec = self.codec()
        body = self.prepare(messages, codec, stream=True, max_tokens=max_tokens)
        accepted = observe_request(self, body)

        async def receive() -> AsyncIterator[object]:
            """发送当前请求；至多允许一次专用文件恢复，不与循环的流重试相乘。"""
            async with httpx.AsyncClient(
                timeout=self.timeout, transport=self.async_transport, follow_redirects=False
            ) as client:
                request = await self.prepare_body(body, client)
                for attempt in range(2):
                    async with client.stream(
                        'POST',
                        protocol_url(self.base_url, self.protocol, codec.resource),
                        headers=self.headers(),
                        json=request,
                    ) as response:
                        if not response.is_success:
                            await response.aread()
                            recovered = (
                                await self.recover_request(response, request, client, body)
                                if attempt == 0
                                else None
                            )
                            if recovered is not None:
                                request = recovered
                                continue
                            raise_status(response)
                        await asyncio.to_thread(accepted, request)
                        async for event in sse_events(response):
                            if event.get('error') and self.protocol == 'openai-completions':
                                raise ValueError('Chat Completions 流返回错误，响应未完成')
                            for item in codec.event(event):
                                yield item
                        return

        return CancellableStream(
            {},
            body,
            receiver=receive,
            on_request_error=lambda exc: record_request_failure(self, exc),
            first_chunk_timeout=getattr(self, 'first_chunk_timeout', None),
        )

    def invoke(self, messages: MessageInput, *, max_tokens: int | None = None) -> AssistantMessage:
        """非流式调用；示例：model.invoke(history) 用于上下文摘要。"""
        codec = self.codec()
        body = self.prepare(messages, codec, stream=False, max_tokens=max_tokens)
        accepted = observe_request(self, body)

        async def send() -> JsonObject:
            """与流式请求共用附件准备及一次失效恢复，不改变历史。"""
            async with httpx.AsyncClient(
                timeout=self.timeout, transport=self.async_transport, follow_redirects=False
            ) as client:
                prepared = await self.prepare_body(body, client)
                for attempt in range(2):
                    response = await client.post(
                        protocol_url(self.base_url, self.protocol, codec.resource),
                        headers=self.headers(),
                        json=prepared,
                    )
                    if not response.is_success and attempt == 0:
                        recovered = await self.recover_request(response, prepared, client, body)
                        if recovered is not None:
                            prepared = recovered
                            continue
                    raise_status(response)
                    await asyncio.to_thread(accepted, prepared)
                    return response.json()
            raise RuntimeError('模型请求没有完成')

        try:
            return codec.parse(asyncio.run(send()))
        except Exception as exc:
            record_request_failure(self, exc)
            raise

    def parse_response(self, response: JsonObject) -> AssistantMessage:
        """按当前协议解析完整响应，供统一适配接口及测试使用。"""
        return self.codec().parse(response)
