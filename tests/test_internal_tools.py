'''通过 Worker 的本地工具适配器验证权限及截图投影。示例：python -m unittest discover -s tests。'''

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from jsonschema import Draft7Validator

from agent_org.host import Host
from agent_org.harness import configuration as cfg
from agent_org.harness.context.messages import ToolCall
from agent_org.harness.model.protocol_model import ProtocolModel
from agent_org.harness.capabilities.tools.builtin import MANIFEST
from agent_org.harness.capabilities.tools.catalog import directory_tools
from agent_org.harness.capabilities.tools.contracts import SkillSpec
from agent_org.harness.capabilities.tools.presentation import PurposeExtension
from agent_org.harness.capabilities.tools.strict_codec import _compile, decode_arguments, encode_arguments
from agent_org.sandbox.session import TOOL_OPERATIONS


class BuiltinToolsTest(TestCase):
    '''在隔离会话执行 Harness 内置工具。示例：运行 test_view_image 验证图片输入。'''

    def setUp(self) -> None:
        '''创建与 Worker 一致的适配器。示例：self.call("view_image", path=path)。'''
        self.host = Host(sandbox_directory=None)
        self.adapter = self.host.tools
        self.state = self.host.open_worker("内置工具")
        self.state.extensions.add(PurposeExtension())
        self.addCleanup(self.host.close)

    def call(self, name: str, **fields: object) -> dict[str, object]:
        '''校验并执行一个本地工具。示例：self.call("view_image", path=path) 返回截图引用。'''
        call = ToolCall("local", name, {"purpose": "验证本地工具", **fields})
        result, = self.adapter.execute_tool_calls([call], state=self.state)
        return result.content

    def test_builtin_manifest(self) -> None:
        '''检查包内清单、操作映射和可见性。例如未绑定时也完整发布已注册工具。'''
        entries = directory_tools(MANIFEST)
        names = [entry.id for entry in entries]
        self.assertCountEqual(names, ["skill", "view_image", *TOOL_OPERATIONS])
        specs = self.state.scope.registry.specs()
        self.assertEqual([spec.name for spec in specs], names)
        for spec in specs:
            with self.subTest(tool=spec.name):
                self.assertTrue(
                    spec.function.__module__.startswith("agent_org.harness.capabilities.tools.builtin.")
                )
                protected = spec.name in TOOL_OPERATIONS
                self.assertEqual(getattr(spec.function, "requires_sandbox", False), protected)
                fields = spec.model_schema()["function"]["parameters"]["properties"]
                self.assertFalse({"state", "invoke", "auth"}.intersection(fields))
        snapshot = self.adapter.snapshot(state=self.state)
        self.assertEqual(set(snapshot.schemas()), set(names))

    def test_builtin_limits_per_host(self) -> None:
        '''复用同一组 Python 模块时各宿主独立固定上限，例如第二个宿主增加作业等待上限。'''
        limits = {
            "read_file": ("max_bytes", cfg.FILE_READ_MAX_BYTES),
            "powershell": ("timeout_ms", cfg.JOB_MAX_TIMEOUT_MS),
            "wait_job": ("wait_timeout_ms", cfg.JOB_MAX_WAIT_MS),
        }
        with patch.multiple(
            cfg,
            FILE_READ_MAX_BYTES=cfg.FILE_READ_MAX_BYTES + 1,
            JOB_MAX_TIMEOUT_MS=cfg.JOB_MAX_TIMEOUT_MS + 1,
            JOB_MAX_WAIT_MS=cfg.JOB_MAX_WAIT_MS + 1,
        ):
            second = Host(sandbox_directory=None)
            self.addCleanup(second.close)

        # 配置恢复后，两个宿主均应维持创建时的定义。
        for state, delta in ((self.state, 0), (second.open_worker("另一宿主"), 1)):
            specs = {spec.name: spec for spec in state.scope.registry.specs()}
            for name, (field, limit) in limits.items():
                schema = specs[name].model_schema()["function"]["parameters"]
                self.assertEqual(schema["properties"][field]["maximum"], limit + delta)

    def test_custom_catalog_keeps_sandbox_definitions(self) -> None:
        '''显式旧目录替换常驻项，沙箱定义仍由包提供。例如空目录仍发布内置沙箱工具。'''
        with TemporaryDirectory() as directory:
            host = Host(sandbox_directory=None, skills_directory=directory)
            try:
                state = host.open_worker("旧目录")
                snapshot = host.tools.snapshot(state=state)
                self.assertEqual(set(snapshot.schemas()), set(TOOL_OPERATIONS))
                names = {spec.name for spec in state.scope.registry.specs()}
                self.assertEqual(names, set(TOOL_OPERATIONS))
            finally:
                host.close()

    def test_schema_and_permissions(self) -> None:
        '''校验普通和严格调用，以及独立停用。示例：停用 view_image 后仍发布 skill。'''
        snapshot = self.adapter.snapshot(state=self.state)
        name = "view_image"
        args = {"path": "/workspace/evidence/screenshots/a.png", "purpose": "查看截图"}
        spec = next(spec for spec in snapshot.specs if spec.name == name)
        schema = spec.model_schema()["function"]["parameters"]
        Draft7Validator(schema).validate(args)
        wire_args = encode_arguments(args, schema)
        Draft7Validator(_compile(schema, schema)).validate(wire_args)
        self.assertEqual(decode_arguments(wire_args, schema), args)
        self.state.configure_plugins({"builtin." + name: False})
        call = ToolCall("stale", name, args)
        rejected, = self.adapter.execute_tool_calls([call], state=self.state, snapshot=snapshot)
        self.assertFalse(rejected.content["success"])
        self.assertIn("skill", [tool.name for tool in self.adapter.snapshot(state=self.state).specs])

    def test_view_image(self) -> None:
        '''执行真实工具并验证下一次模型请求收到图片。示例：用临时 PNG 检查消息和访问边界。'''
        path = "/workspace/evidence/screenshots/sample.png"
        unbound = self.call("view_image", path=path)
        self.assertEqual(unbound["error"]["code"], "IMAGE_CONTEXT_NOT_BOUND")
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.state.context_directory = directory
            unavailable = self.call("view_image", path=path)
            self.assertEqual(unavailable["error"]["code"], "IMAGE_INPUT_UNAVAILABLE")
            self.state.image_inputs_enabled = True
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

    def test_skill_name_schema(self) -> None:
        '''普通和严格模式均只发布 name。例如 quote 不需要 purpose，也不接受旧字段。'''
        snapshot = self.adapter.snapshot(state=self.state)
        skill = next(spec for spec in snapshot.specs if spec.name == "skill")
        definition = skill.model_schema()["function"]
        self.assertIn("先调用", definition["description"])
        schema = definition["parameters"]
        arguments = {"name": "quote"}
        for published in (schema, _compile(schema, schema)):
            self.assertEqual(set(published["properties"]), {"name"})
            self.assertEqual(published["required"], ["name"])
            self.assertEqual(published["properties"]["name"]["type"], "string")
            validator = Draft7Validator(published)
            validator.validate(arguments)
            for invalid in (
                {}, {"name": ""}, {"name": "  "}, {"name": 1},
                {"query": "quote"}, {**arguments, "purpose": "读取报价流程"},
            ):
                self.assertFalse(validator.is_valid(invalid))
        snapshot.instructions(strict=True)
        self.assertEqual(decode_arguments(encode_arguments(arguments, schema), schema), arguments)

    def test_skill_mixed_batch(self) -> None:
        '''同一批次分别检查参数。例如仅 skill 免填用途，查看图片仍然需要用途。'''
        self.state.register_skills([SkillSpec("quote", "报价流程", "先核对税费。")])
        calls = [
            ToolCall("原参数", "skill", {"query": "quote", "purpose": "读取流程"}),
            ToolCall("多余字段", "skill", {"name": "quote", "purpose": "读取流程"}),
            ToolCall("名称", "skill", {"name": "quote"}),
            ToolCall("截图", "view_image", {"path": "/workspace/evidence/screenshots/a.png"}),
        ]
        old, extra, loaded, image = self.adapter.execute_tool_calls(calls, state=self.state)
        for rejected in (old, extra):
            self.assertEqual(rejected.content["error"]["code"], "INVALID_TOOL_ARGUMENTS")
        self.assertEqual(loaded.content, "先核对税费。")
        self.assertEqual(image.content["error"]["code"], "INVALID_TOOL_PURPOSE")
