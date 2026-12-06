'''将单个会话已授权的工具通过 MCP stdio 发布，复用 Worker 的注册、校验和调用逻辑。'''

import asyncio
from base64 import b64encode
from collections.abc import Callable
from contextlib import redirect_stdout, suppress
from dataclasses import replace
import json
import sys
from typing import TextIO
from uuid import uuid4

import anyio
from mcp import types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server

from ..context.messages import ToolCall
from ..log import record
from ..model.browser_paths import resolve_screenshot_reference
from ..model.image_base64 import read_image
from ..tools.adapter import ToolAdapter, ToolSnapshot
from ..tools.documentation import render_documentation
from ..tools.presentation import PurposeExtension


class _DeliveredOutput:
    '''在 stdio 回复实际刷出后确认交付。例如 stdout.flush() 失败时保留原文件观测和游标。'''

    def __init__(self, stream: TextIO, confirm: Callable[[str], None]) -> None:
        '''包装本连接的输出，stdio_server 对每条 JSON-RPC 消息依次 write 和 flush。'''
        self.stream: TextIO = stream
        self.confirm: Callable[[str], None] = confirm
        self.pending: str = ''

    def write(self, line: str) -> int:
        '''写入完整回复。例如成功写出一条响应后等待 flush 再确认。'''
        size = self.stream.write(line)
        if size != len(line):
            raise OSError('MCP 回复未完整写入')
        self.pending = line
        return size

    def flush(self) -> None:
        '''先刷新传输，再核对实际发出的内容。例如客户端断开导致刷新失败时不推进游标。'''
        self.stream.flush()
        line, self.pending = self.pending, ''
        if line:
            self.confirm(line)


class AdapterMCPServer:
    '''一个客户端独占一个适配器。示例：await AdapterMCPServer(adapter).run_stdio()。'''

    def __init__(self, adapter: ToolAdapter) -> None:
        '''接管宿主配置好的适配器。示例：AdapterMCPServer(ToolAdapter.from_functions([echo]))。'''
        self.adapter: ToolAdapter = adapter
        if "presentation.purpose" not in adapter.extensions:
            adapter.extensions.add(PurposeExtension())
        adapter.extensions.freeze()
        self._calls: asyncio.Lock = asyncio.Lock()
        self._worker: asyncio.Task[types.CallToolResult] | None = None
        self._shutdown: asyncio.Task[None] | None = None
        self._connection_id: str = uuid4().hex
        self._wire_delivery: bool = False
        self._last_delivery: asyncio.Future[None] | None = None
        self._pending_delivery: dict[str | int, tuple[str, asyncio.Future[None]]] = {}
        self.server: Server = Server("agent-org")
        self.server.list_tools()(self.list_tools)
        # 适配器校验参数并提供字段路径，保持 MCP 和 Worker 的拒绝原因一致。
        self.server.call_tool(validate_input=False)(self.call_tool)

    def _published_snapshot(self) -> ToolSnapshot:
        '''出站连接的会话授权仅供 Worker 使用。示例：列举与执行共用此入站视图。'''
        snapshot = self.adapter.snapshot()
        specs = tuple(spec for spec in snapshot.specs if not spec.outbound_only)
        return replace(snapshot, specs=specs)

    async def list_tools(self) -> list[types.Tool]:
        '''读取目前启用的工具和字段说明。示例：await server.list_tools()。'''
        if self.adapter.closed:
            return []
        snapshot = self._published_snapshot()
        definitions = [spec.model_schema()["function"] for spec in snapshot.specs]
        schemas = {item["name"]: item["parameters"] for item in definitions}
        tools: list[types.Tool] = []
        for spec, item in zip(snapshot.specs, definitions, strict=True):
            description = item["description"]
            if spec.instructions:
                description += "\n\n" + render_documentation(spec.instructions, schemas)
            tools.append(types.Tool(
                name=spec.name,
                description=description,
                inputSchema=schemas[spec.name],
            ))
        return tools

    def _execute(self, name: str, arguments: dict[str, object], call_id: str) -> types.CallToolResult:
        '''执行一次调用并保留结构化结果。示例：_execute("skill", args)。'''
        call = ToolCall(call_id, name, arguments)
        message, = self.adapter.execute_tool_calls(
            [call], parallel=False, snapshot=self._published_snapshot(),
        )
        value = message.content
        text = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False, allow_nan=False,
        )
        failed = isinstance(value, dict) and (
            value.get("success") is False or value.get("ok") is False
        )
        result = types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structuredContent=value if isinstance(value, dict) else None,
            isError=failed,
        )
        if name == "view_image" and isinstance(value, dict) and value.get("success") is True:
            directory = self.adapter.context_directory
            if directory is None:
                raise ValueError("IMAGE_CONTEXT_NOT_BOUND")
            screenshots = directory / "screenshots"
            path = resolve_screenshot_reference(value["data"]["path"], screenshots)
            bound = self.adapter.sandbox_tools
            raw, mime = read_image(path, allowed_directory=screenshots,
                                   reader=bound.session.read_screenshot if bound else None)
            result.content.append(types.ImageContent(
                type="image",
                data=b64encode(raw).decode("ascii"),
                mimeType=mime,
            ))
        return result

    def _confirm_wire(self, line: str) -> None:
        '''由连接写者据实际输出确认一个原调用。例如 list 通知不会推进任何作业游标。'''
        if not self._pending_delivery:
            return
        wire = json.loads(line)
        pending = self._pending_delivery.pop(wire.get('id'), None)
        if pending is None:
            return
        call_id, delivered = pending
        value = wire.get('result', {}).get('structuredContent')
        bound = self.adapter.sandbox_tools
        if bound is not None and isinstance(value, dict):
            bound.confirm_result(call_id, value)
        delivered.get_loop().call_soon_threadsafe(self._delivered, delivered)

    @staticmethod
    def _delivered(future: asyncio.Future[None]) -> None:
        '''在线程安全的事件循环回调中唤醒下一次调用。例如客户端读后立即写也能使用刚送达的版本。'''
        if not future.done():
            future.set_result(None)

    async def call_tool(self, name: str, arguments: dict[str, object]) -> types.CallToolResult:
        '''串行执行客户端请求；取消在途调用会结束会话。示例：await server.call_tool("skill", args)。'''
        async with self._calls:
            if self._last_delivery is not None:
                await asyncio.shield(self._last_delivery)
            before = self.adapter.active_skill_ids
            request_id: str | int | None = None
            with suppress(LookupError):
                request_id = self.server.request_context.request_id
            suffix = json.dumps(request_id, ensure_ascii=False) if request_id is not None else uuid4().hex
            call_id = f'mcp_{self._connection_id}_{suffix}'
            self._worker = asyncio.create_task(asyncio.to_thread(self._execute, name, arguments, call_id))
            try:
                result = await asyncio.shield(self._worker)
            except asyncio.CancelledError:
                with anyio.CancelScope(shield=True):
                    await self.aclose()
                raise
            except Exception as error:
                await self.aclose()
                record(
                    "mcp.tool_failed",
                    component="tool",
                    level="ERROR",
                    reason="MCP 调用或结果编码失败，已关闭工具会话",
                    exception=error,
                    name=name,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="MCP_TOOL_FAILED")],
                    isError=True,
                )
            finally:
                self._worker = None
            if self.adapter.active_skill_ids != before:
                # 已完成的调用无需因通知投递失败而重做；重新列举会得到最新目录。
                with suppress(Exception):
                    await self.server.request_context.session.send_tool_list_changed()
            if (self._wire_delivery and request_id is not None and self.adapter.sandbox_tools is not None
                    and isinstance(result.structuredContent, dict)):
                delivered = asyncio.get_running_loop().create_future()
                self._pending_delivery[request_id] = (call_id, delivered)
                self._last_delivery = delivered
            return result

    async def _drain(self) -> None:
        '''关闭适配器并收回执行线程。示例：由 aclose() 为同一会话调用一次。'''
        try:
            await asyncio.to_thread(self.adapter.close)
        finally:
            if self._worker is not None:
                await asyncio.gather(self._worker, return_exceptions=True)

    async def aclose(self) -> None:
        '''停止准入并等待在途调用完成清理。示例：await server.aclose()。'''
        if self._shutdown is None:
            self.adapter.request_cancel()
            self._shutdown = asyncio.create_task(self._drain())
        await asyncio.shield(self._shutdown)

    async def run_stdio(self, output: TextIO | None = None) -> None:
        '''运行至客户端断开并释放资源。示例：await server.run_stdio()。'''
        stream = output if output is not None else sys.stdout
        writer = anyio.wrap_file(_DeliveredOutput(stream, self._confirm_wire))
        self._wire_delivery = True
        try:
            with redirect_stdout(sys.stderr):
                async with stdio_server(stdout=writer) as (receive, send):
                    options = self.server.create_initialization_options(
                        notification_options=NotificationOptions(tools_changed=True),
                    )
                    await self.server.run(receive, send, options)
        finally:
            self._wire_delivery = False
            if self._last_delivery is not None and not self._last_delivery.done():
                self._last_delivery.cancel()
            with anyio.CancelScope(shield=True):
                await self.aclose()
