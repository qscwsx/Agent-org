'''通过 Worker 的本地工具适配器验证等待、权限及截图投影。示例：python -m unittest discover -s tests。'''

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from jsonschema import Draft7Validator

from agent_org.harness.configuration import WAIT_MAX_SECONDS
from agent_org.harness.context.messages import ToolCall
from agent_org.harness.model.protocol_model import ProtocolModel
from agent_org.harness.task_waits import tool_turn
from agent_org.harness.tools.adapter import ToolAdapter
from agent_org.harness.tools.presentation import PurposeExtension
from agent_org.harness.tools.strict_codec import _compile, decode_arguments, encode_arguments


class BuiltinToolsTest(TestCase):
    '''使用隔离会话执行根目录的真实工具。示例：运行 test_wait_notifications 验证提前唤醒。'''

    def setUp(self) -> None:
        '''创建与 Worker 一致的适配器。示例：self.call("wait", seconds=0)。'''
        self.adapter = ToolAdapter()
        self.adapter.extensions.add(PurposeExtension())
        self.addCleanup(self.adapter.close)

    def call(self, name: str, **fields: object) -> dict[str, object]:
        '''校验并执行一个本地工具。示例：self.call("wait", seconds=0) 返回 completed。'''
        call = ToolCall("local", name, {"purpose": "验证本地工具", **fields})
        result, = self.adapter.execute_tool_calls([call])
        return result.content

    def test_wait_contract(self) -> None:
        '''检查定时、参数拒绝、会话隔离和宿主恢复。示例：恢复已完成任务后零等待读取。'''
        self.assertEqual(self.call("wait", seconds=0)["status"], "completed")
        for seconds in (-1, WAIT_MAX_SECONDS + 1, True):
            self.assertFalse(self.call("wait", seconds=seconds)["success"])
        self.assertFalse(self.call("wait", seconds=0, task_id="quote")["success"])
        self.adapter.task_waits.publish("quote", ready=False)
        self.assertEqual(self.call("wait", seconds=0, task_id="quote")["status"], "timed_out")
        self.adapter.task_waits.publish("quote", ready=True)
        ready = self.call("wait", seconds=WAIT_MAX_SECONDS, task_id="quote")
        self.assertEqual(ready["status"], "ready")
        other = ToolAdapter()
        self.addCleanup(other.close)
        self.assertEqual(other.task_waits.wait("quote", 0), "unknown_task")
        other.task_waits.publish("quote", ready=True)
        self.assertEqual(other.task_waits.wait("quote", 0), "ready")

    def test_wait_notifications(self) -> None:
        '''等待目标任务时仍可独立工作；就绪和中断均能及时唤醒。示例：先完成纪要再通知报价。'''
        for interrupt in (False, True):
            self.adapter.task_waits.publish("quote", ready=False)
            condition = self.adapter.task_waits._condition
            original_wait = condition.wait
            entered = Event()

            def observed_wait(timeout: float | None = None) -> bool:
                '''标记已订阅的等待。示例：测试线程在 entered 后发布通知。'''
                entered.set()
                return original_wait(timeout)

            with patch.object(condition, "wait", observed_wait), ThreadPoolExecutor() as pool:
                pending = pool.submit(self.call, "wait", seconds=3, task_id="quote")
                self.assertTrue(entered.wait(1))
                self.adapter.task_waits.publish("minutes", ready=True)
                self.assertEqual(self.call("wait", seconds=0, task_id="minutes")["status"], "ready")
                self.assertFalse(pending.done())
                if interrupt:
                    self.adapter.interrupt_calls()
                else:
                    self.adapter.task_waits.publish("quote", ready=True)
                self.assertEqual(pending.result(1)["status"], "cancelled" if interrupt else "ready")
        cancelled = Event()
        cancelled.set()
        with tool_turn(cancelled):
            self.assertEqual(self.call("wait", seconds=3)["status"], "cancelled")
        self.assertEqual(self.call("wait", seconds=0)["status"], "completed")

    def test_schema_and_permissions(self) -> None:
        '''校验普通和严格调用，以及独立停用。示例：只停用等待时仍发布 view_image。'''
        snapshot = self.adapter.snapshot()
        for name, args in (
            ("wait", {"seconds": 0, "task_id": "quote", "purpose": "检查就绪"}),
            ("view_image", {"path": "/workspace/evidence/screenshots/a.png", "purpose": "查看截图"}),
        ):
            spec = next(spec for spec in snapshot.specs if spec.name == name)
            schema = spec.model_schema()["function"]["parameters"]
            Draft7Validator(schema).validate(args)
            wire_args = encode_arguments(args, schema)
            Draft7Validator(_compile(schema, schema)).validate(wire_args)
            self.assertEqual(decode_arguments(wire_args, schema), args)
            self.adapter.configure_plugins({"builtin." + name: False})
            call = ToolCall("stale", name, args)
            rejected, = self.adapter.execute_tool_calls([call], snapshot=snapshot)
            self.assertFalse(rejected.content["success"])
            self.assertIn("skill", [tool.name for tool in self.adapter.snapshot().specs])

    def test_view_image(self) -> None:
        '''执行真实工具并验证下一次模型请求收到图片。示例：用临时 PNG 检查消息和访问边界。'''
        path = "/workspace/evidence/screenshots/sample.png"
        unbound = self.call("view_image", path=path)
        self.assertEqual(unbound["error"]["code"], "IMAGE_CONTEXT_NOT_BOUND")
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.adapter.context_directory = directory
            unavailable = self.call("view_image", path=path)
            self.assertEqual(unavailable["error"]["code"], "IMAGE_INPUT_UNAVAILABLE")
            self.adapter.image_inputs_enabled = True
            folder = directory / "screenshots"
            folder.mkdir()
            self.assertEqual(self.call("view_image", path=path)["error"]["code"], "IMAGE_NOT_FOUND")
            for invalid in (str(folder / "sample.png"), path.replace("sample.png", "../other.png")):
                rejected = self.call("view_image", path=invalid)
                self.assertEqual(rejected["error"]["code"], "INVALID_IMAGE_PATH")
            (folder / "sample.png").write_bytes(b"invalid")
            self.assertFalse(self.call("view_image", path=path)["success"])
            Image.new("RGB", (2, 2)).save(folder / "sample.png")
            result = self.call("view_image", path=path)
            self.assertEqual(result["evidence"], [{"type": "screenshot", "path": path}])
            model = ProtocolModel(
                "fixture-credential", "fixture", base_url="https://fixture.invalid/v1",
                protocol="openai-completions", images=True,
            )
            self.addCleanup(model.client.close)
            model.bind_screenshot_directory(folder)
            messages = [
                {"role": "assistant", "tool_calls": [{"id": "local", "function": {
                    "name": "view_image", "arguments": json.dumps({"path": path}),
                }}]},
                {"role": "tool", "tool_call_id": "local", "content": json.dumps(result)},
            ]
            projected = model.project_screenshots(messages)
            self.assertIn("data:image/png;base64,", json.dumps(projected[-1]))
            self.assertNotIn("base64", json.dumps(messages))
