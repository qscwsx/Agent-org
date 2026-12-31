"""复核 2e225e2 中被判不可达、实际在隔离测试期间执行过的 39 个定义。

Python 3.12 的 PY_START 记录了 147 项跨平台用例中的 36 项命中，另有 3 个
Pydantic 校验器在加载测试模块时执行。以下只保存回归期望，分析器不读取这些名单。
"""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from diagnostics import Analysis
from sources import CONFIG, Settings, working


PRODUCTION: set[str] = {
    "capabilities.plugins.packages._ManifestLoader.construct_mapping",
    "mcp_services.MCPServices._invoke",
    "model_providers.config.ModelEntry.check_input",
    "model_providers.config.ReasoningOptions.check_default",
    "model_providers.config.ReasoningOptions.check_levels",
    "sandbox_delivery.DeliveryLedger.begin",
    "sandbox_tools.SandboxTools._invoke",
    "sandbox_tools.SandboxTools.dispatch.claim",
    "sandbox_tools.SandboxTools.dispatch.complete",
    "sandbox_tools.SandboxTools.dispatch.invoke",
    "sandbox_tools.SandboxTools.dispatch.read",
    "sandbox_tools.SandboxTools.model_description",
    "sandbox_tools.SandboxTools.prepare_batch",
    "sandbox_tools.SandboxTools.prepare_batch.scope",
    "sandbox_tools.SandboxTools.read_screenshot",
    "tool_scope.ToolScope.install_hook.remove",
    "tool_scope.ToolScope.install_hook.renew_targets",
    "tool_scope._matches",
    "tool_scope.tool_instructions",
}

TEST: set[str] = {
    "capabilities.tools.registry.ToolNamespace.restrict",
    "runtime.WorkerRuntime.add_batch_hook",
    "runtime.WorkerRuntime.configure_tools",
    "runtime.WorkerRuntime.get_skill_path",
    "runtime.WorkerRuntime.plugin_details",
    "runtime.WorkerRuntime.restrict_tools",
    "tool_scope.ToolScope.add_batch_hook",
    "tool_scope.ToolScope.restrict",
    "worker_plugins.PluginBindings.details",
    "worker_plugins.PluginBindings.restrict_tools",
    "worker_skills.SkillState.get_skill_path",
}

UNCERTAIN: set[str] = {
    "capabilities.tools.contracts.transform_tool",
    "capabilities.tools.contracts.transform_tool.invoke",
    "capabilities.tools.contracts.transform_tool.invoke.admitted",
    "capabilities.tools.extensions.InputExtension.decorate",
    "capabilities.tools.extensions.without_extension",
    "model.protocols.common.assistant",
    "model.protocols.common.native_record",
    "model.protocols.common.replay",
    "model.protocols.messages.MessagesProtocol.finish",
}


class EvidenceTests(unittest.TestCase):
    """按实际仓库的生产和测试源码验证，禁止用隐藏告警代替路径判定。"""

    def test_executed_symbols(self) -> None:
        root = Path(__file__).resolve().parents[4]
        cfg = Settings.parse((root / CONFIG).read_text(encoding="utf-8"))
        report = Analysis(working(root, cfg, ["src", "tests"]), cfg, False)
        observed = PRODUCTION | TEST | UNCERTAIN
        self.assertEqual(len(observed), 39)
        for suffix in sorted(observed):
            name = "agent_org.harness." + suffix
            with self.subTest(name=name):
                self.assertIn(name, report.graph.nodes)
                self.assertNotIn(name, report.islands)
                self.assertNotIn(name, report.suppressed)
                if suffix in PRODUCTION:
                    self.assertIn(name, report.live)
                elif suffix in TEST:
                    self.assertIn(name, report.tested)
                    self.assertNotIn(name, report.possible)
                elif name not in report.live and name not in report.tested:
                    self.assertIn(name, report.possible)
                    self.assertIn("←", report.reasons[name])
