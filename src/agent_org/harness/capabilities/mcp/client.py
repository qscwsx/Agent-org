"""为 Worker 宿主提供出站 MCP 连接测试、会话工具选择和调用。示例见 documents/subsystems/mcp-client.md。"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
import os
from typing import Annotated, Literal

from anyio.from_thread import start_blocking_portal
import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field

from ... import configuration
from .remote_tools import RemoteTool, describe_remote


class HttpEndpoint(BaseModel):
    '''HTTP 服务地址及认证头的环境变量引用。示例：HttpEndpoint(url="https://example.org/mcp")。'''

    model_config = ConfigDict(extra="forbid", frozen=True)
    transport: Literal["streamable-http"] = "streamable-http"
    url: AnyHttpUrl
    headers_from_env: dict[str, str] = Field(default_factory=dict)


class StdioEndpoint(BaseModel):
    '''宿主预先信任的本地命令。示例：StdioEndpoint(command=python, args=("fixture.py",))。'''

    model_config = ConfigDict(extra="forbid", frozen=True)
    transport: Literal["stdio"] = "stdio"
    command: str = Field(min_length=1)
    args: tuple[str, ...] = ()
    env_from_host: tuple[str, ...] = ()


class ServiceSelection(BaseModel):
    '''可序列化的单服务配置。示例：ServiceSelection.model_validate(saved) 恢复宿主保存的选择。'''

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    endpoint: Annotated[HttpEndpoint | StdioEndpoint, Field(discriminator="transport")]
    enabled: bool = Field(default=False, strict=True)
    tools: frozenset[str] = frozenset()


class ServiceStatus(BaseModel):
    '''业务界面的服务目录和勾选状态。示例：status.model_dump(mode="json")。'''

    id: str
    state: Literal["disabled", "connected", "failed"]
    selected: frozenset[str]
    catalog: tuple[RemoteTool, ...]
    error: str | None = None


def diagnostic(stage: str, error: BaseException) -> str:
    '''给业务层返回阶段和可操作的错误类型。示例：认证失败返回 connect: HTTP 401。'''
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    if isinstance(error, httpx.HTTPStatusError):
        reason = f"HTTP {error.response.status_code}"
    elif isinstance(error, KeyError):
        reason = "凭据环境变量未配置"
    elif isinstance(error, ValueError) and str(error).startswith("MCP_"):
        reason = str(error)
    else:
        reason = type(error).__name__
    return f"{stage}: {reason}"


@asynccontextmanager
async def open_session(
    config: ServiceSelection, changed: asyncio.Event,
) -> AsyncIterator[ClientSession]:
    '''在同一任务内进入并释放传输和 SDK 会话。示例：async with open_session(config, event)。'''
    async def notified(message: object) -> None:
        '''目录通知只唤醒所属连接。示例：SDK 投递 ToolListChangedNotification。'''
        if isinstance(message, types.ServerNotification) and isinstance(
            message.root, types.ToolListChangedNotification
        ):
            changed.set()

    async with AsyncExitStack() as stack:
        endpoint = config.endpoint
        deadline = configuration.MCP_DISCOVERY_TIMEOUT_SECONDS
        async with asyncio.timeout(deadline):
            if isinstance(endpoint, StdioEndpoint):
                params = StdioServerParameters(
                    command=endpoint.command, args=list(endpoint.args),
                    env={key: os.environ[key] for key in endpoint.env_from_host},
                )
                reader, writer = await stack.enter_async_context(stdio_client(params))
            else:
                headers = {k: os.environ[v] for k, v in endpoint.headers_from_env.items()}
                http = await stack.enter_async_context(httpx.AsyncClient(
                    headers=headers, timeout=configuration.MCP_CALL_TIMEOUT_SECONDS,
                ))
                reader, writer, _ = await stack.enter_async_context(
                    streamable_http_client(str(endpoint.url), http_client=http),
                )
            session = await stack.enter_async_context(ClientSession(
                reader, writer, message_handler=notified,
                read_timeout_seconds=timedelta(seconds=configuration.MCP_CALL_TIMEOUT_SECONDS),
            ))
            hello = await session.initialize()
            if hello.capabilities.tools is None:
                raise ValueError("MCP_TOOLS_UNAVAILABLE")
        yield session


async def read_catalog(session: ClientSession, server: str) -> tuple[RemoteTool, ...]:
    '''读取所有目录页并检测名称冲突。示例：await read_catalog(session, "quotes")。'''
    cursor: str | None = None
    seen: set[str] = set()
    tools: list[RemoteTool] = []
    async with asyncio.timeout(configuration.MCP_DISCOVERY_TIMEOUT_SECONDS):
        while True:
            page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
            tools.extend(describe_remote(server, tool) for tool in page.tools)
            cursor = page.nextCursor
            if cursor is None:
                break
            if cursor in seen:
                raise ValueError("MCP_REPEATED_CURSOR")
            seen.add(cursor)
    names = Counter(tool.public_name for tool in tools)
    return tuple(
        tool.model_copy(update={"issue": "公开名称冲突"}) if names[tool.public_name] > 1 else tool
        for tool in tools
    )


async def _probe(config: ServiceSelection) -> ServiceStatus:
    '''临时握手并列目录，始终释放资源。示例：await _probe(config)。'''
    stage = "connect"
    try:
        async with asyncio.timeout(configuration.MCP_DISCOVERY_TIMEOUT_SECONDS):
            async with open_session(config, asyncio.Event()) as session:
                stage = "list_tools"
                catalog = await read_catalog(session, config.id)
        return ServiceStatus(
            id=config.id, state="connected", selected=config.tools, catalog=catalog,
        )
    except Exception as error:
        return ServiceStatus(
            id=config.id, state="failed", selected=config.tools, catalog=(),
            error=diagnostic(stage, error),
        )


def test_connection(config: ServiceSelection) -> ServiceStatus:
    '''在独立连接测试配置，返回阶段及工具目录。示例：report = test_connection(draft)。'''
    with start_blocking_portal() as portal:
        return portal.call(_probe, config)
