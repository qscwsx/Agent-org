'''用内存中的报价和纪要 Worker 验证能力层的共享、隔离和失败清理。'''

from unittest import TestCase

from agent_org.host import Host
from agent_org.sandbox.session import TOOL_OPERATIONS
from agent_org.harness.capabilities.tools import SkillSpec
from agent_org.harness.context.messages import ToolCall


class CapabilityManagerTest(TestCase):
    '''用宿主入口装配独立能力。例如运行 test_worker_isolation 检查两个 Worker 的目录。'''

    def test_worker_isolation(self) -> None:
        '''宿主共用适配器，仅报价可读报价流程，关闭报价后纪要的工具仍可用。'''
        host = Host(sandbox_directory=None)
        self.addCleanup(host.close)
        guide = SkillSpec("tax", "报价流程", "先确认税费口径。")
        quote = host.open_worker(
            "报价",
            skills=[guide],
            plugins={"builtin.view_image": False},
        )
        notes = host.open_worker("纪要")
        self.assertIs(quote.engine, host.tools)
        self.assertIs(notes.engine, host.tools)
        first = host.tools.snapshot(state=quote)
        self.assertEqual(first.catalog, (("tax", "报价流程"),))
        self.assertEqual(set(first.schemas()), {"skill", *TOOL_OPERATIONS})
        call = ToolCall("读取", "skill", {"name": "tax"})
        result, = host.tools.execute_tool_calls([call], state=quote, snapshot=first)
        self.assertEqual(result.content, guide.content)
        host.close_worker(quote)
        second = host.tools.snapshot(state=notes)
        self.assertEqual(second.catalog, ())
        self.assertEqual(set(second.schemas()), {"skill", "view_image", *TOOL_OPERATIONS})
        self.assertFalse(notes.active_skill_ids)

    def test_failed_setup_releases_worker(self) -> None:
        '''重复 Skill 导致装配失败后，同一身份可以重新创建且不会继承旧配置。'''
        host = Host(sandbox_directory=None, functions=[])
        self.addCleanup(host.close)
        guide = SkillSpec("tax", "税费", "核对口径。")
        with self.assertRaisesRegex(ValueError, "Duplicate plugin ID"):
            host.open_worker("报价", skills=[guide, guide])
        quote = host.open_worker("报价")
        self.assertEqual(quote.get_skill_descriptions(), [])
        self.assertEqual(set(host.tools.snapshot(state=quote).schemas()), set(TOOL_OPERATIONS))

    def test_foreign_mcp_worker(self) -> None:
        '''例如宿主 A 尝试给宿主 B 的 Worker 创建 MCP 服务，应在启动连接前拒绝。'''
        host = Host(sandbox_directory=None)
        self.addCleanup(host.close)
        other = Host(sandbox_directory=None)
        self.addCleanup(other.close)
        with self.assertRaisesRegex(ValueError, "WORKER_SCOPE_MISMATCH"):
            host.capabilities.open_mcp(other.open_worker("纪要"))
