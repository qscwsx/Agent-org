'''用本地 stdio 客户端和临时插件验证 MCP。示例：python -m unittest discover -s tests。'''

import asyncio
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from PIL import Image

from agent_org.harness.mcp.server import AdapterMCPServer
from agent_org.harness.tools.adapter import DEFAULT_SKILLS_DIRECTORY, ToolAdapter


class MCPToolsTest(unittest.IsolatedAsyncioTestCase):
    '''覆盖真实协议和宿主授权两条入口。示例：通过 unittest 运行本类全部方法。'''

    async def test_stdio(self) -> None:
        '''验证握手、校验、激活、通知、续读及新连接。示例：在临时目录读取两页样本。'''
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copytree(DEFAULT_SKILLS_DIRECTORY / "common", root / "common")
            plugin = root / "notes"
            plugin.mkdir()
            manifest = {
                "id": "notes",
                "name": "笔记",
                "description": "读取隔离测试笔记。",
                "skill": "SKILL.md",
                "registry_path": "notes.py",
                "function_name": ["read_note"],
            }
            (plugin / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
            (plugin / "SKILL.md").write_text("隔离笔记。", encoding="utf-8")
            (plugin / "notes.py").write_text(
                "'''提供隔离测试笔记。'''\n"
                "def read_note(cursor: int = 0) -> dict[str, int | None]:\n"
                "    '''按游标读取一页，例如 read_note(0)。'''\n"
                "    print('工具诊断')\n"
                "    return {'page': cursor, 'next': 1 if cursor == 0 else None}\n",
                encoding="utf-8",
            )
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "agent_org.mcp", "--tools-dir", str(root)],
                env={
                    "PYTHONPATH": str(DEFAULT_SKILLS_DIRECTORY.parent / "src"),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONNOUSERSITE": "1",
                    "PYTHONUTF8": "1",
                },
            )
            notified = asyncio.Event()

            async def observe(message: object) -> None:
                '''记录客户端收到的目录变更。例如收到 ToolListChangedNotification 后唤醒测试。'''
                if isinstance(message, types.ServerNotification) and isinstance(
                    message.root, types.ToolListChangedNotification
                ):
                    notified.set()

            async with stdio_client(params) as streams:
                async with ClientSession(*streams, message_handler=observe) as client:
                    hello = await client.initialize()
                    self.assertTrue(hello.capabilities.tools.listChanged)
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    self.assertEqual(set(tools), {"skill", "wait", "view_image"})
                    tool = tools["skill"]
                    self.assertEqual(set(tool.inputSchema["required"]), {"query", "purpose"})
                    rejected = await client.call_tool("skill", {"query": "list all"})
                    self.assertTrue(rejected.isError)
                    self.assertEqual(
                        rejected.structuredContent["error"]["code"], "INVALID_TOOL_PURPOSE",
                    )
                    args = {"purpose": "校验隔离笔记"}
                    hidden = await client.call_tool("read_note", args)
                    self.assertEqual(hidden.structuredContent["error"]["code"], "UNKNOWN_TOOL")
                    catalog = await client.call_tool("skill", {**args, "query": "list all"})
                    self.assertEqual(json.loads(catalog.content[0].text)[0]["id"], "notes")
                    loaded = await client.call_tool("skill", {**args, "query": "notes"})
                    self.assertEqual(loaded.content[0].text, "隔离笔记。")
                    await asyncio.wait_for(notified.wait(), timeout=5)
                    names = [item.name for item in (await client.list_tools()).tools]
                    self.assertIn("read_note", names)
                    invalid = await client.call_tool("read_note", {**args, "cursor": "一"})
                    self.assertTrue(invalid.isError)
                    first = await client.call_tool("read_note", args)
                    second = await client.call_tool(
                        "read_note", {**args, "cursor": first.structuredContent["next"]},
                    )
                    self.assertEqual(second.structuredContent, {"page": 1, "next": None})
            async with stdio_client(params) as streams:
                async with ClientSession(*streams) as client:
                    await client.initialize()
                    names = [item.name for item in (await client.list_tools()).tools]
                    self.assertCountEqual(names, ["skill", "wait", "view_image"])

    async def test_disabled(self) -> None:
        '''验证新会话服从宿主插件设置。示例：禁用 builtin.skills 后列举、调用均不可用。'''
        adapter = ToolAdapter()
        adapter.configure_plugins({"builtin.skills": False})
        server = AdapterMCPServer(adapter)
        self.addAsyncCleanup(server.aclose)
        self.assertCountEqual([t.name for t in await server.list_tools()], ["wait", "view_image"])
        result = await server.call_tool("skill", {"purpose": "验证停用", "query": "list all"})
        self.assertTrue(result.isError)
        self.assertEqual(result.structuredContent["error"]["code"], "UNKNOWN_TOOL")

    async def test_worker_schema(self) -> None:
        '''验证 Worker 普通和严格模式都能发布根目录工具。示例：编码并解码目录查询。'''
        from jsonschema import Draft7Validator

        from agent_org.harness.tools.strict_codec import decode_arguments, encode_arguments

        server = AdapterMCPServer(ToolAdapter())
        self.addAsyncCleanup(server.aclose)
        snapshot = server.adapter.snapshot()
        tool = next(item for item in await server.list_tools() if item.name == "skill")
        spec = next(s for s in snapshot.specs if s.name == tool.name)
        definition = spec.model_schema()["function"]
        schema = definition["parameters"]
        self.assertEqual(tool.inputSchema, schema)
        self.assertEqual(tool.description, definition["description"])
        self.assertNotIn("purpose", tool.description)
        self.assertIn("具体目的", schema["properties"]["purpose"]["description"])
        self.assertIn("purpose", schema["required"])
        args = {"query": "list all", "purpose": "检查技能目录"}
        validator = Draft7Validator(schema)
        validator.validate(args)
        for invalid in ({"query": "list all"}, {**args, "purpose": ""}, {**args, "purpose": "  "}):
            self.assertFalse(validator.is_valid(invalid))
        snapshot.instructions(strict=True)
        self.assertEqual(decode_arguments(encode_arguments(args, schema), schema), args)

    async def test_cancel(self) -> None:
        '''验证取消在途调用会结束适配器并收回线程。示例：取消正在等待的隔离工具。'''
        entered, finished = Event(), Event()
        adapter = ToolAdapter.from_functions([])

        def hold() -> str:
            '''等待测试适配器取消。示例：hold() 返回结束标记。'''
            entered.set()
            adapter._cancel_event.wait(5)
            finished.set()
            return "结束"

        adapter.register_tools([hold])
        server = AdapterMCPServer(adapter)
        self.addAsyncCleanup(server.aclose)
        task = asyncio.create_task(server.call_tool("hold", {"purpose": "验证取消"}))
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(finished.is_set())
        self.assertTrue(adapter.closed)
        self.assertEqual(await server.list_tools(), [])

    async def test_image(self) -> None:
        '''验证宿主截图以 MCP 图片块交付。示例：读取临时会话的单像素 PNG。'''
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            screenshots = directory / "screenshots"
            screenshots.mkdir()
            Image.new("RGB", (1, 1)).save(screenshots / "sample.png")
            adapter = ToolAdapter()
            adapter.context_directory = directory
            adapter.image_inputs_enabled = True
            server = AdapterMCPServer(adapter)
            self.addAsyncCleanup(server.aclose)
            result = await server.call_tool("view_image", {
                "path": "/workspace/evidence/screenshots/sample.png",
                "purpose": "查看隔离图片",
            })
            self.assertFalse(result.isError)
            self.assertEqual(result.content[1].mimeType, "image/png")
