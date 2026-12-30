'''将 MCP 目录变化发布到指定运行时，管理连接、取消和回收。'''

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from threading import Lock

from anyio.from_thread import start_blocking_portal
import httpx
from mcp import ClientSession, types
from mcp.shared.exceptions import McpError

from . import configuration
from .worker_tools import WorkerTools
from .runtime import WorkerRuntime
from .capabilities.mcp.client import (
    ServiceSelection,
    ServiceStatus,
    diagnostic,
    open_session,
    read_catalog,
)
from .capabilities.mcp import unknown_result
from .capabilities.mcp.remote_tools import RemoteRequest, RemoteTool, remote_spec
from .capabilities.tools.contracts import ToolSpec


class _Binding:
    '''一个会话内某个服务的连接及已发布定义。示例：binding.apply(catalog) 更新选择。'''

    def __init__(
        self,
        worker: WorkerRuntime,
        config: ServiceSelection,
    ) -> None:
        '''在宿主后台事件循环中构造。例如 _Binding(worker, config)。'''
        self.worker: WorkerRuntime = worker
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
            id=self.config.id,
            state=state,
            selected=self.config.tools,
            catalog=self.catalog,
            error=self.error,
        ).model_copy(deep=True)

    def apply(self, catalog: tuple[RemoteTool, ...]) -> None:
        '''原子发布目录与已选工具交集。示例：空选择会撤销本服务所有工具。'''
        # 同一目录只修改勾选时，保住未变工具的身份，使在途快照继续有效。
        existing = {spec.name: spec for spec in self.specs} if catalog is self.catalog else {}
        specs = tuple(
            existing.get(tool.public_name) or remote_spec(tool, self.config.id)
            for tool in catalog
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

    async def call(self, request_data: RemoteRequest) -> dict[str, object]:
        '''发送前核对目录代次和选择，传输异常保留结果未知状态。示例：await binding.call(data)。'''
        name = next((
            spec.name for spec in self.specs
            if getattr(spec.function, 'remote_ticket', None) == request_data.ticket
        ), None)
        tool = next((entry for entry in self.catalog if entry.public_name == name), None)
        if (
            self.worker.closed
            or self.session is None
            or self.changed.is_set()
            or tool is None
            or tool.name not in self.config.tools
        ):
            return {
                "success": False,
                "status": "not_started",
                "error": {
                    "code": "MCP_TOOL_UNAVAILABLE",
                    "message": "工具未获本次准入，请求未发出。",
                },
            }
        request = asyncio.create_task(self.session.call_tool(tool.name, request_data.arguments))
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
            self.error = diagnostic("call_tool", error)
            await self.stop()
            reason = (
                "等待远端回执超时。" if isinstance(error, TimeoutError) else "MCP 调用异常中断。"
            )
            return {
                **unknown_result("MCP_CALL_UNCONFIRMED", reason),
                "reason": type(error).__name__,
            }
        finally:
            self.pending.discard(request)
        if any(block.type != "text" for block in result.content):
            return {"success": False, "error": {"code": "MCP_CONTENT_UNSUPPORTED"}}
        return {
            "success": not result.isError,
            "isError": result.isError,
            "content": [{"type": "text", "text": block.text} for block in result.content],
            "structuredContent": result.structuredContent,
        }

    async def run(self) -> None:
        '''连接任务管理 SDK 生命周期及目录刷新。示例：asyncio.create_task(binding.run())。'''
        stage = "connect"
        try:
            async with open_session(self.config, self.changed) as session:
                self.session = session
                while True:
                    self.changed.clear()
                    stage = "list_tools"
                    catalog = await read_catalog(session, self.config.id)
                    if self.changed.is_set():
                        continue
                    self.apply(catalog)
                    if not self.ready.done():
                        self.ready.set_result(None)
                    await self.changed.wait()
                    # 刷新期间收回旧代，撤销的工具不能通过旧快照再次准入。
                    self.apply(())
        except Exception as error:
            self.error = diagnostic(stage, error)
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
    '''宿主出站服务入口。adapter 负责核对关键字 state 所指定的会话。

    例如 services = MCPServices(adapter, state=state)，再调用 services.configure(saved)。
    关闭会话时自动回收连接和线程。
    '''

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
            binding = _Binding(self._worker, config)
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

    def invoke(self, request: RemoteRequest) -> dict[str, object]:
        '''在连接所属事件循环按登记身份执行 request。例如 services.invoke(request)。

        目录变化、重连和停用后不能重用旧身份。定义不持有连接、事件循环或运行时。
        '''
        return self._portal.call(self._invoke, request)

    async def _invoke(self, request: RemoteRequest) -> dict[str, object]:
        binding = self._bindings.get(request.service)
        if binding is None:
            raise ValueError('MCP_TOOL_UNAVAILABLE')
        return await binding.call(request)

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
