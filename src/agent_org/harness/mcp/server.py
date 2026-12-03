'''将单个会话已授权的工具通过 MCP stdio 发布，复用 Worker 的注册、校验和调用逻辑。'''

import asyncio
from base64 import b64encode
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

    def _execute(self, name: str, arguments: dict[str, object]) -> types.CallToolResult:
        '''执行一次调用并保留结构化结果。示例：_execute("skill", args)。'''
        call = ToolCall("mcp_" + uuid4().hex, name, arguments)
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
            raw, mime = read_image(path, allowed_directory=screenshots)
            result.content.append(types.ImageContent(
                type="image",
                data=b64encode(raw).decode("ascii"),
                mimeType=mime,
            ))
        return result

    async def call_tool(self, name: str, arguments: dict[str, object]) -> types.CallToolResult:
        '''串行执行客户端请求；取消在途调用会结束会话。示例：await server.call_tool("skill", args)。'''
        async with self._calls:
            before = self.adapter.active_skill_ids
            self._worker = asyncio.create_task(asyncio.to_thread(self._execute, name, arguments))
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
        writer = anyio.wrap_file(output if output is not None else sys.stdout)
        try:
            with redirect_stdout(sys.stderr):
                async with stdio_server(stdout=writer) as (receive, send):
                    options = self.server.create_initialization_options(
                        notification_options=NotificationOptions(tools_changed=True),
                    )
                    await self.server.run(receive, send, options)
        finally:
            with anyio.CancelScope(shield=True):
                await self.aclose()
