'''以隔离报价服务验证出站 MCP 探测、选择和转发。示例：python -m unittest discover -s tests。'''

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
import sys
from threading import Event, Thread
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP
import httpx
import uvicorn

from agent_org.host import Host
from sandbox_catalog import SANDBOX_NAMES
from check_capabilities import captured_upper
from agent_org.harness.context.messages import ToolCall, ToolMessage
from agent_org.harness.session import ConversationSession
from agent_org.harness.agent_loop.loop import AgentLoop
from agent_org.harness.model.protocol_model import ProtocolModel
from agent_org.harness.capabilities.mcp.client import (
    HttpEndpoint, ServiceSelection, StdioEndpoint, test_connection as probe,
)
from agent_org.harness.mcp_services import MCPServices
from agent_org.harness.tool_scope import WorkerSnapshot
from agent_org.harness.capabilities.tools.presentation import PurposeExtension
from agent_org.harness.capabilities.tools.strict_codec import decode_arguments, encode_arguments


class ClientTest(unittest.TestCase):
    '''覆盖宿主设置和 Worker 执行入口。示例：用 unittest 运行本类。'''

    def setUp(self) -> None:
        '''为每个用例创建隔离宿主及其报价 Worker。示例：self.services.configure(self.config)。'''
        self.host = Host(sandbox_directory=None)
        self.addCleanup(self.host.close)
        self.adapter = self.host.tools
        self.state = self.host.open_worker("报价员")
        self.state.extensions.add(PurposeExtension())
        self.services = self.host.open_mcp(self.state)
        fixture = Path(__file__).parent / "fixtures" / "mcp_quotes.py"
        self.config = ServiceSelection(
            id="quotes", endpoint=StdioEndpoint(command=sys.executable, args=("-s", str(fixture))),
            enabled=True, tools={"read"},
        )

    def call(
        self, name: str, fields: dict[str, object], snapshot: WorkerSnapshot | None = None,
    ) -> dict:
        '''通过实际快照分派。示例：self.call("read", {"currency": "CNY"})。'''
        call = ToolCall("one", "mcp__quotes__" + name, {**fields, "purpose": "核对报价"})
        message, = self.adapter.execute_tool_calls([call], snapshot=snapshot, state=self.state)
        return message.content

    def test_selection_and_calls(self) -> None:
        '''验证探测、分页、部分勾选、旧快照与重启配置。示例：先启用 read，再改选 retire。'''
        report = probe(self.config)
        self.assertEqual(report.state, "connected")
        self.assertEqual(
            [t.name for t in report.catalog], ["read", "retire", "slow", "disconnect", "conflict"],
        )
        self.assertIn("purpose", report.catalog[-1].issue)
        self.assertEqual(self.services.statuses(), [])
        self.assertEqual(self.call("read", {})["error"]["code"], "UNKNOWN_TOOL")
        self.assertEqual(self.services.configure(self.config).state, "connected")
        snapshot = self.adapter.snapshot(state=self.state)
        spec = next(t for t in snapshot.specs if t.name == "mcp__quotes__read")
        self.assertEqual(captured_upper(spec), [])
        params = spec.model_schema()["function"]["parameters"]
        fields = {"currency": "CNY", "purpose": "核对报价"}
        self.assertEqual(set(params["required"]), set(fields))
        self.assertEqual(decode_arguments(encode_arguments(fields, params), params), fields)
        self.assertFalse(self.call("read", {"currency": "XXX"})["success"])
        first = self.call("read", {"currency": "CNY"})["structuredContent"]
        self.assertEqual(first, {"args": {"currency": "CNY"}, "calls": 1, "next": 1})
        second = self.call("read", {"currency": "CNY", "cursor": first["next"]})
        self.assertIsNone(second["structuredContent"]["next"])
        self.services.configure(self.config)
        self.assertTrue(self.call("read", {"currency": "USD"}, snapshot)["success"])
        self.assertFalse(self.call("retire", {})["success"])
        changed = self.config.model_copy(update={"tools": frozenset({"retire"})})
        self.services.configure(changed)
        self.assertFalse(self.call("read", {"currency": "CNY"}, snapshot)["success"])
        self.assertTrue(self.call("retire", {})["success"])
        empty = self.services.configure(changed.model_copy(update={"tools": frozenset()}))
        self.assertEqual(empty.state, "connected")
        self.assertFalse(self.call("retire", {})["success"])
        self.services.configure(changed.model_copy(update={"enabled": False}))
        self.assertFalse(self.call("retire", {})["success"])
        restored = ServiceSelection.model_validate_json(self.config.model_dump_json())
        self.services.configure(restored)
        self.assertTrue(self.call("read", {"currency": "CNY"})["success"])

    def test_toggle_another_tool_preserves_admission(self) -> None:
        """改选同一服务的另一项时，保留项沿用原代理，撤销再选的旧调用失效。"""
        both = self.config.model_copy(update={"tools": frozenset({"read", "retire"})})
        self.services.configure(both)
        original = self.adapter.snapshot(state=self.state)
        with patch.object(
            self.state, "replace_tool_set", wraps=self.state.replace_tool_set,
        ) as apply:
            self.services.configure(self.config)
            self.assertTrue(self.call("read", {"currency": "CNY"}, original)["success"])
            self.services.configure(both)
        changes = [
            ([tool.name for tool in old], [tool.name for tool in new])
            for (old, new), _ in apply.call_args_list
        ]
        name = "mcp__quotes__retire"
        self.assertEqual(changes, [([name], []), ([], [name])])
        self.assertTrue(self.call("read", {"currency": "USD"}, original)["success"])
        self.assertEqual(self.call("retire", {}, original)["error"]["code"], "TOOL_REVOKED")

    def test_refresh(self) -> None:
        '''验证远端撤销和会话隔离。示例：旧快照中的 read 被服务端撤销。'''
        selected = self.config.model_copy(update={"tools": frozenset({"retire", "read"})})
        self.services.configure(selected)
        other = self.host.open_worker("纪要")
        other_names = [s.name for s in self.adapter.snapshot(state=other).specs]
        self.assertCountEqual(other_names, ["skill", "view_image", *SANDBOX_NAMES])
        snapshot = self.adapter.snapshot(state=self.state)
        self.assertTrue(self.call("retire", {})["success"])
        deadline = monotonic() + 5
        while monotonic() < deadline:
            names = {item.name for item in self.services.statuses()[0].catalog}
            if "retire" in names and "read" not in names:
                break
            sleep(0.02)
        self.assertIn("retire", names)
        self.assertNotIn("read", names)
        self.assertFalse(self.call("read", {"currency": "CNY"}, snapshot)["success"])

    def test_independent_services(self) -> None:
        '''两个服务独立勾选和停用。示例：关闭 quotes 后 notes 的工具仍可调用。'''
        self.services.configure(self.config)
        self.services.configure(self.config.model_copy(update={"id": "notes"}))
        self.services.configure(self.config.model_copy(update={"enabled": False}))
        statuses = {s.id: s.state for s in self.services.statuses()}
        self.assertEqual(statuses, {"quotes": "disabled", "notes": "connected"})
        call = ToolCall("note", "mcp__notes__read", {"purpose": "核对笔记", "currency": "USD"})
        result, = self.adapter.execute_tool_calls([call], state=self.state)
        self.assertTrue(result.content["success"])
        self.assertFalse(self.call("read", {"currency": "CNY"})["success"])

    def test_shared_worker_service_scopes(self) -> None:
        """两个同名服务使用各自的测试账户和回执。关闭其中一个 Worker 后另一个仍可续读。"""
        host = Host(sandbox_directory=None)
        self.addCleanup(host.close)
        first, second = (host.open_worker(key) for key in ('报价-1', '报价-2'))
        with TemporaryDirectory() as temporary:
            for index, state in enumerate((first, second), 1):
                receipt = Path(temporary) / str(index)
                receipt.write_text('报价\n' * index, encoding='utf-8')
                services = MCPServices(host.tools, state=state)
                config = self.config.model_copy(update={
                    'endpoint': self.config.endpoint.model_copy(update={
                        'args': (*self.config.endpoint.args, str(receipt)),
                    }),
                    'tools': frozenset({'receipt'}),
                })
                self.assertEqual(services.configure(config).state, 'connected')
            query = ToolCall('同一编号', 'mcp__quotes__receipt', {'record': '报价'})
            original = host.tools.snapshot(state=second)
            for expected, state in enumerate((first, second), 1):
                result, = host.tools.execute_tool_calls([query], state=state)
                self.assertEqual(result.content['structuredContent']['count'], expected)
            host.close_worker(first)
            result, = host.tools.execute_tool_calls([query], state=second, snapshot=original)
            self.assertEqual(result.content['structuredContent']['count'], 2)

    def test_unreachable(self) -> None:
        '''失败探测与启用只影响指定服务。示例：临时无效命令返回 connect 阶段。'''
        missing = StdioEndpoint(command="missing-mcp-fixture-xyz")
        bad = self.config.model_copy(update={"endpoint": missing})
        self.assertEqual(probe(bad).state, "failed")
        self.assertIn("connect", self.services.configure(bad).error)
        names = [s.name for s in self.adapter.snapshot(state=self.state).specs]
        self.assertCountEqual(names, ["skill", "view_image", *SANDBOX_NAMES])

    def test_interrupt_and_uncertain_outcome(self) -> None:
        '''验证本地取消和发送后断线。示例：临时回执中每个动作恰好出现一次。'''
        with TemporaryDirectory() as temporary, ThreadPoolExecutor() as pool:
            receipt = Path(temporary) / "receipt"
            endpoint = self.config.endpoint
            settings = self.config.model_copy(update={
                "endpoint": endpoint.model_copy(update={"args": (*endpoint.args, str(receipt))}),
                "tools": frozenset({"slow", "disconnect"}),
            })
            self.assertEqual(self.services.configure(settings).state, "connected")
            pending = pool.submit(self.call, "slow", {})
            deadline = monotonic() + 5
            while not receipt.exists() and monotonic() < deadline:
                sleep(0.02)
            self.assertTrue(receipt.exists())
            self.state.interrupt_calls()
            self.assertEqual(pending.result(timeout=2)["error"]["code"], "MCP_CALL_CANCELLED")
            lost = self.call("disconnect", {})
            self.assertFalse(lost["success"])
            self.assertEqual(lost["outcome"], "unknown")
            expected = ["slow", "disconnect"]
            self.assertEqual(receipt.read_text(encoding="utf-8").splitlines(), expected)
            self.assertEqual(self.services.statuses()[0].state, "failed")
            self.assertEqual(self.services.configure(settings).state, "connected")
            self.assertEqual(receipt.read_text(encoding="utf-8").splitlines(), expected)

    def test_host_restriction(self) -> None:
        '''收紧 Worker 权限后，重新挂载服务也无法恢复禁用工具。示例：只允许 skill。'''
        self.services.configure(self.config)
        self.state.restrict_tools(["skill"])
        self.services.configure(self.config)
        self.assertEqual([s.name for s in self.adapter.snapshot(state=self.state).specs], ["skill"])

    def test_restored_worker_queries_original_receipt(self) -> None:
        '''模拟服务写入一次后断线，收到结果通知时中断 Worker，再按原业务编号查询。'''
        from test_sandbox_harness import _Replay

        with TemporaryDirectory() as temporary:
            receipt = Path(temporary) / 'receipt'
            journal = Path(temporary) / 'worker.jsonl'
            endpoint = self.config.endpoint
            settings = self.config.model_copy(update={
                'endpoint': endpoint.model_copy(update={'args': (*endpoint.args, str(receipt))}),
                'tools': frozenset({'disconnect', 'receipt'}),
            })
            self.assertEqual(self.services.configure(settings).state, 'connected')
            send = ToolCall('原调用', 'mcp__quotes__disconnect', {'purpose': '发送测试纪要'})

            def interrupt(event: dict[str, object]) -> None:
                '''在结果写入历史之后中断，检查客户端观察到的断联原因。'''
                if event['type'] == 'tool_end':
                    self.assertEqual(event['output']['outcome'], 'unknown')
                    self.assertIn('断开', event['output']['error']['message'])
                    raise InterruptedError('模拟回执通知时中断')

            with self.assertRaisesRegex(InterruptedError, '通知时中断'):
                ConversationSession('核实发送', journal).run(
                    '发送', model=_Replay([send]), adapter=self.adapter, state=self.state,
                    cancel_event=Event(), on_event=interrupt,
                )
            self.assertEqual(receipt.read_text().splitlines(), ['disconnect'])
            self.assertEqual(self.services.configure(settings).state, 'connected')
            restored = ConversationSession.restore('核实发送', journal)
            query = ToolCall('核实', 'mcp__quotes__receipt', {'record': 'disconnect', 'purpose': '查回执'})
            replay = _Replay([query, None])
            restored.run('核实原操作', model=replay, adapter=self.adapter, state=self.state, cancel_event=Event())
            original, = [m for m in replay.requests[0] if m.get('tool_call_id') == send.id]
            self.assertEqual(original['content']['outcome'], 'unknown')
            lookup, = [m for m in restored.history if isinstance(m, ToolMessage) and m.tool_call_id == query.id]
            self.assertEqual(lookup.content['structuredContent'], {'count': 1})
            self.assertEqual(receipt.read_text().splitlines(), ['disconnect'])

    def test_worker_round_trip(self) -> None:
        '''回放两轮模型响应，核对实际工具 Schema 和返回消息。示例：一次合法报价查询后结束。'''
        self.services.configure(self.config)
        requests: list[dict] = []

        def replay(request: httpx.Request) -> httpx.Response:
            '''返回工具调用或结束帧。示例：第二次请求携带报价结果。'''
            requests.append(json.loads(request.content))
            delta = {"content": "报价已收到"}
            reason = "stop"
            if len(requests) == 1:
                delta = {"tool_calls": [{
                    "index": 0, "id": "quote-1", "type": "function",
                    "function": {
                        "name": "mcp__quotes__read",
                        "arguments": json.dumps({"currency": "CNY", "purpose": "读取报价"}),
                    },
                }]}
                reason = "tool_calls"
            frame = {
                "id": "fixture", "object": "chat.completion.chunk", "model": "replay", "created": 0,
                "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
            }
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                text="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n",
            )

        model = ProtocolModel(
            "fixture-credential", "replay", base_url="https://fixture.invalid/v1",
            protocol="openai-completions", async_transport=httpx.MockTransport(replay),
        )
        self.addCleanup(model.client.close)
        from test_sandbox_harness import _Binding
        with TemporaryDirectory() as directory:
            sandbox = _Binding(Path(directory), '报价员')
            sandbox.operations['fs.write'] = 'deny'
            self.state.attach_sandbox(sandbox.manager, auth=sandbox.session_id)
            try:
                loop = AgentLoop(model, "隔离报价测试", self.adapter, state=self.state, console_output=False)
                result = loop.run("读取报价", output_path=Path(directory) / "fixture.jsonl")
            finally:
                self.host.close()
        self.assertEqual(result.content, "报价已收到")
        self.assertEqual(len(requests), 2)
        functions = [t["function"] for t in requests[0]["tools"]]
        write = next(tool for tool in functions if tool["name"] == "write_file")
        self.assertNotIn('auth', write['parameters']['properties'])
        self.assertNotIn(sandbox.session_id, json.dumps(requests, ensure_ascii=False))
        remote = next(tool for tool in functions if tool["name"] == "mcp__quotes__read")
        self.assertEqual(remote["parameters"]["properties"]["currency"]["enum"], ["CNY", "USD"])
        message = next(m for m in requests[1]["messages"] if m["role"] == "tool")
        self.assertEqual(message["tool_call_id"], "quote-1")
        payload = json.loads(message["content"])["structuredContent"]
        self.assertEqual(payload["calls"], 1)
        self.assertEqual(payload["args"], {"currency": "CNY"})

    def test_http(self) -> None:
        '''通过回环 HTTP 地址探测并调用工具。示例：查一条隔离报价。'''
        upstream = FastMCP("quotes", stateless_http=True, json_response=True)

        @upstream.tool()
        def read(currency: str) -> str:
            '''回显测试币种。示例：read("CNY") 返回 CNY。'''
            return currency

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            config = uvicorn.Config(upstream.streamable_http_app(), log_level="error")
            server = uvicorn.Server(config)
            thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = monotonic() + 5
                while not server.started and monotonic() < deadline:
                    sleep(0.02)
                self.assertTrue(server.started)
                endpoint = HttpEndpoint(url=f"http://127.0.0.1:{port}/mcp")
                settings = self.config.model_copy(update={"endpoint": endpoint})
                self.assertEqual(probe(settings).state, "connected")
                self.assertEqual(self.services.configure(settings).state, "connected")
                result = self.call("read", {"currency": "CNY"})
                self.assertEqual(result["content"][0]["text"], "CNY")
            finally:
                self.services.close()
                server.should_exit = True
                thread.join(5)
