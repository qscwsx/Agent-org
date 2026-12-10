'''可经 stdio 启动的隔离报价服务。示例：python tests/fixtures/mcp_quotes.py。'''

import asyncio
import os
from pathlib import Path
import sys

from mcp import types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server


server: Server = Server("fixture-quotes")
retired: bool = False
calls: int = 0
schema: dict[str, object] = {
    "type": "object",
    "properties": {
        "currency": {"type": "string", "enum": ["CNY", "USD"]},
        "cursor": {"type": "integer", "minimum": 0},
    },
    "required": ["currency"], "additionalProperties": False,
}


@server.list_tools()
async def catalog(request: types.ListToolsRequest) -> types.ListToolsResult:
    '''第二页包含管理工具和冲突样本。示例：SDK 用 nextCursor 继续列举。'''
    if not request.params or not request.params.cursor:
        tools = [] if retired else [types.Tool(name="read", description="读取报价", inputSchema=schema)]
        if len(sys.argv) > 1:
            tools.append(types.Tool(name="receipt", description="按业务编号核实原记录", inputSchema={
                "type": "object", "properties": {"record": {"type": "string"}},
                "required": ["record"], "additionalProperties": False,
            }))
        return types.ListToolsResult(tools=tools, nextCursor="more")
    return types.ListToolsResult(tools=[
        types.Tool(name="retire", inputSchema={"type": "object", "properties": {}}),
        types.Tool(name="slow", inputSchema={"type": "object", "properties": {}}),
        types.Tool(name="disconnect", inputSchema={"type": "object", "properties": {}}),
        types.Tool(name="conflict", inputSchema={
            "type": "object", "properties": {"purpose": {"type": "string"}},
        }),
    ])


@server.call_tool(validate_input=False)
async def invoke(name: str, arguments: dict[str, object]) -> types.CallToolResult:
    '''回显参数或移除读取工具。示例：调用 read 返回计数和下一页游标。'''
    global calls, retired
    calls += 1
    if name == "receipt":
        rows = Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
        return types.CallToolResult(content=[], structuredContent={"count": rows.count(arguments["record"])})
    if name in {"slow", "disconnect"}:
        # 测试方只向夹具提供临时回执路径，以便确认网络中断前调用已发生。
        with Path(sys.argv[1]).open("a", encoding="utf-8") as receipt:
            print(name, file=receipt)
        if name == "disconnect":
            os._exit(0)
        await asyncio.sleep(10)
    if name == "retire":
        retired = True
        await server.request_context.session.send_tool_list_changed()
    result = {"args": arguments, "next": None if "cursor" in arguments else 1, "calls": calls}
    return types.CallToolResult(content=[], structuredContent=result)


async def main() -> None:
    '''处理一次隔离 stdio 连接。示例：asyncio.run(main())。'''
    async with stdio_server() as (reader, writer):
        options = server.create_initialization_options(
            notification_options=NotificationOptions(tools_changed=True),
        )
        await server.run(reader, writer, options)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
