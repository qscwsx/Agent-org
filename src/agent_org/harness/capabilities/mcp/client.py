"""为 Worker 宿主提供出站 MCP 连接测试、会话工具选择和调用。示例见 documents/subsystems/mcp-client.md。"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from datetime import timedelta
import os
from typing import Annotated, Literal
from threading import Lock

from anyio.from_thread import BlockingPortal, start_blocking_portal
import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field

from ... import configuration
from ...worker_tools import WorkerTools
from ...runtime import WorkerRuntime
from ..tools.contracts import ToolSpec
from . import unknown_result
from .remote_tools import RemoteTool, describe_remote, remote_spec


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


def _diagnostic(stage: str, error: BaseException) -> str:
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
async def _session(
    config: ServiceSelection, changed: asyncio.Event,
) -> AsyncIterator[ClientSession]:
    '''在同一任务内进入并释放传输和 SDK 会话。示例：async with _session(config, event)。'''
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


async def _catalog(session: ClientSession, server: str) -> tuple[RemoteTool, ...]:
    '''读取所有目录页并检测名称冲突。示例：await _catalog(session, "quotes")。'''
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
            async with _session(config, asyncio.Event()) as session:
                stage = "list_tools"
                catalog = await _catalog(session, config.id)
        return ServiceStatus(
            id=config.id, state="connected", selected=config.tools, catalog=catalog,
        )
    except Exception as error:
        return ServiceStatus(
            id=config.id, state="failed", selected=config.tools, catalog=(),
            error=_diagnostic(stage, error),
        )


def test_connection(config: ServiceSelection) -> ServiceStatus:
    '''在独立连接测试配置，返回阶段及工具目录。示例：report = test_connection(draft)。'''
    with start_blocking_portal() as portal:
        return portal.call(_probe, config)


class _Binding:
    '''一个会话内某个服务的连接及已发布定义。示例：binding.apply(catalog) 更新选择。'''

    def __init__(
        self, worker: WorkerRuntime, portal: BlockingPortal, config: ServiceSelection,
    ) -> None:
        '''在宿主后台事件循环中构造。例如 _Binding(worker, portal, config)。'''
        self.worker: WorkerRuntime = worker
        self.portal = portal
        self.config = config
        self.changed = asyncio.Event()
        self.ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.catalog: tuple[RemoteTool, ...] = ()
        self.specs: tuple[ToolSpec, ...] = ()
        self.session: ClientSession | None = None
        self.task: asyncio.Task[None] | None = None
        self.pending: set[asyncio.Task[types.CallToolResult]] = set()
        self.error: str | None = None

    def status(self) -> ServiceStatus:
        '''生成可展示的状态副本。示例：binding.status().selected。'''
        state = "disabled" if not self.config.enabled else "failed"
        if self.session is not None and self.ready.done():
            state = "connected"
        return ServiceStatus(
            id=self.config.id, state=state, selected=self.config.tools,
            catalog=self.catalog, error=self.error,
        ).model_copy(deep=True)

    def apply(self, catalog: tuple[RemoteTool, ...]) -> None:
        '''原子发布目录与已选工具交集。示例：空选择会撤销本服务所有工具。'''
        # 同一目录只修改勾选时，保住未变工具的身份，使在途快照继续有效。
        existing = {spec.name: spec for spec in self.specs} if catalog is self.catalog else {}
        specs = tuple(
            existing.get(tool.public_name) or remote_spec(tool, self.invoke) for tool in catalog
            if tool.name in self.config.tools and tool.issue is None
        )
        if specs != self.specs:
            # 只把实际增删或替换的定义交给注册表，未变项无需重做包装和校验。
            before = {spec.name: spec for spec in self.specs}
            after = {spec.name: spec for spec in specs}
            removed = [spec for spec in self.specs if after.get(spec.name) is not spec]
            added = [spec for spec in specs if before.get(spec.name) is not spec]
            self.worker.replace_tool_set(removed, added)
        self.catalog, self.specs = catalog, specs

    def invoke(self, tool: RemoteTool, args: dict[str, object]) -> dict[str, object]:
        '''从 Worker 线程转发一次业务调用。示例：binding.invoke(tool, fields)。'''
        return self.portal.call(self._call, tool, args)

    async def _call(self, tool: RemoteTool, args: dict[str, object]) -> dict[str, object]:
        '''发送前核对目录代次和选择，传输异常保留结果未知状态。示例：await binding._call(tool, args)。'''
        if (
            self.worker.closed
            or self.session is None
            or self.changed.is_set()
            or tool.name not in self.config.tools
            or not any(current is tool for current in self.catalog)
        ):
            return {
                "success": False, "status": "not_started",
                "error": {"code": "MCP_TOOL_UNAVAILABLE", "message": "工具未获本次准入，请求未发出。"},
            }
        request = asyncio.create_task(self.session.call_tool(tool.name, args))
        self.pending.add(request)
        try:
            async with asyncio.timeout(configuration.MCP_CALL_TIMEOUT_SECONDS):
                result = await request
        except asyncio.CancelledError:
            return unknown_result("MCP_CALL_CANCELLED", "本地已取消等待远端回执。")
        except McpError as error:
            reason = "未取得远端工具回执。"
            if error.error.code == types.CONNECTION_CLOSED:
                self.error = "call_tool: CONNECTION_CLOSED"
                reason = "MCP 连接已断开。"
                await self.stop()
            elif error.error.code == httpx.codes.REQUEST_TIMEOUT:
                reason = "等待远端回执超时。"
            return unknown_result("MCP_REQUEST_ERROR", reason, rpc_code=error.error.code)
        except Exception as error:
            self.error = _diagnostic("call_tool", error)
            await self.stop()
            reason = "等待远端回执超时。" if isinstance(error, TimeoutError) else "MCP 调用异常中断。"
            return {**unknown_result("MCP_CALL_UNCONFIRMED", reason), "reason": type(error).__name__}
        finally:
            self.pending.discard(request)
        if any(block.type != "text" for block in result.content):
            return {"success": False, "error": {"code": "MCP_CONTENT_UNSUPPORTED"}}
        return {
            "success": not result.isError, "isError": result.isError,
            "content": [{"type": "text", "text": block.text} for block in result.content],
            "structuredContent": result.structuredContent,
        }

    async def run(self) -> None:
        '''连接任务管理 SDK 生命周期及目录刷新。示例：asyncio.create_task(binding.run())。'''
        stage = "connect"
        try:
            async with _session(self.config, self.changed) as session:
                self.session = session
                while True:
                    self.changed.clear()
                    stage = "list_tools"
                    catalog = await _catalog(session, self.config.id)
                    if self.changed.is_set():
                        continue
                    self.apply(catalog)
                    if not self.ready.done():
                        self.ready.set_result(None)
                    await self.changed.wait()
                    # 刷新期间收回旧代，撤销的工具不能通过旧快照再次准入。
                    self.apply(())
        except Exception as error:
            self.error = _diagnostic(stage, error)
        finally:
            self.session = None
            self.worker.replace_tool_set(self.specs, ())
            self.specs = ()
            if not self.ready.done():
                self.ready.set_result(None)

    async def stop(self) -> None:
        '''撤销发布并等待传输退出。示例：await binding.stop()。'''
        for request in self.pending:
            request.cancel()
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None


class MCPServices:
    '''宿主会话的出站服务管理入口。示例：services = MCPServices(adapter, state=state)，再调用 services.configure(saved)。'''

    def __init__(self, adapter: WorkerTools, *, state: WorkerRuntime) -> None:
        '''创建专用事件循环并登记会话清理。示例：MCPServices(adapter, state=state)。'''
        self._worker: WorkerRuntime = adapter.worker_state(state)
        self._resources = ExitStack()
        self._close_lock = Lock()
        self._worker.attach_mcp(self)
        try:
            self._portal = self._resources.enter_context(start_blocking_portal())
            self._bindings: dict[str, _Binding] = {}
            self._loop = self._portal.call(asyncio.get_running_loop)
            self._lock = self._portal.call(asyncio.Lock)
            self._resources.callback(self._portal.call, self._stop_all)
            self._worker.add_cleanup(self.close, interrupt=self.interrupt)
        except BaseException:
            self.close()
            raise

    def configure(self, config: ServiceSelection) -> ServiceStatus:
        '''应用单个服务的完整选择。示例：services.configure(ServiceSelection.model_validate(saved))。'''
        return self._portal.call(self._configure, config.model_copy(deep=True))

    async def _configure(self, config: ServiceSelection) -> ServiceStatus:
        '''串行提交宿主配置并返回实际连接状态。示例：关闭服务保留原名勾选集。'''
        async with self._lock:
            previous = self._bindings.get(config.id)
            same_endpoint = previous is not None and previous.config.endpoint == config.endpoint
            if same_endpoint and previous.session is not None and config.enabled:
                old = previous.config
                previous.config = config
                try:
                    previous.apply(previous.catalog)
                except BaseException:
                    previous.config = old
                    raise
                return previous.status()
            if previous:
                await previous.stop()
            binding = _Binding(self._worker, self._portal, config)
            self._bindings[config.id] = binding
            if config.enabled:
                binding.task = asyncio.create_task(binding.run())
                try:
                    async with asyncio.timeout(configuration.MCP_DISCOVERY_TIMEOUT_SECONDS):
                        await asyncio.shield(binding.ready)
                except TimeoutError:
                    await binding.stop()
                    binding.error = "discover: TimeoutError"
            elif same_endpoint:
                binding.catalog = previous.catalog
            return binding.status()

    def statuses(self) -> list[ServiceStatus]:
        '''返回当前会话的服务及逐工具选择。示例：services.statuses()。'''
        return self._portal.call(lambda: [item.status() for item in self._bindings.values()])

    def interrupt(self) -> None:
        '''请求中断在途调用，连接仍可供下一回合使用。示例：services.interrupt()。'''
        def cancel() -> None:
            '''在 SDK 所属线程取消请求。示例：由事件循环调度 cancel()。'''
            for binding in self._bindings.values():
                for request in binding.pending:
                    request.cancel()

        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(cancel)

    async def _stop_all(self) -> None:
        '''关闭本会话的全部出站服务。示例：由 close() 在事件循环中调用。'''
        async with self._lock:
            await asyncio.gather(*(binding.stop() for binding in self._bindings.values()))
            self._bindings.clear()

    def close(self) -> None:
        '''收回远端工具并释放后台线程。示例：由 host.close_worker(state) 自动调用。'''
        with self._close_lock:
            self._resources.close()
            self._worker.detach_mcp(self)
