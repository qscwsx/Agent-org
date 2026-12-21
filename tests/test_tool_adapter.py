"""独立验证目录、路由、凭证隔离和工具回执，无需建立宿主运行环境。"""

from unittest import TestCase

from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.capabilities.tools.contracts import credential_tool
from agent_org.harness.context.messages import ToolCall


def echo(value: str) -> str:
    """原样返回文本。例如 echo('甲') 返回甲。"""
    return value


class IndependentAdapterTest(TestCase):
    """只使用普通函数和内存中的测试后端。"""

    def test_independent_catalog_and_results(self) -> None:
        """查询目录和执行一批调用均不需要 Worker 或回合。"""
        tools = ToolAdapter([echo])
        snap = tools.snapshot()
        self.assertEqual(set(snap.schemas()), {'echo'})
        self.assertEqual(snap.model_tools()[0]['function']['name'], 'echo')
        calls = [
            ToolCall('1', 'missing', {}),
            ToolCall('2', 'echo', {'value': '甲'}),
            ToolCall('3', 'echo', {}),
        ]
        unknown, result, invalid = tools.execute_tool_calls(calls, snapshot=snap)
        self.assertEqual([m.tool_call_id for m in (unknown, result, invalid)], ['1', '2', '3'])
        self.assertEqual(unknown.content['error']['code'], 'UNKNOWN_TOOL')
        self.assertEqual(result.content, '甲')
        self.assertEqual(invalid.content['error']['code'], 'INVALID_TOOL_ARGUMENTS')
        with self.assertRaisesRegex(ValueError, 'OWNER_MISMATCH'):
            ToolAdapter([echo]).execute_tool_calls(calls, snapshot=snap)
        with self.assertRaisesRegex(ValueError, 'Duplicate tool call ID'):
            tools.execute_tool_calls([calls[1], calls[1]])

    def test_credential_exception_is_private(self) -> None:
        """工具抛出的异常可能含后端输入，不能把它写回回执。"""
        @credential_tool
        def fail(*, auth: str | None) -> str:
            """模拟后端异常。"""
            raise ValueError(f'backend failed on {auth}')

        tools = ToolAdapter([fail])
        result, = tools.execute_tool_calls([ToolCall('1', 'fail', {})], auth='仅供内部')
        self.assertEqual(result.content['error']['code'], 'TOOL_EXECUTION_ERROR')
        self.assertNotIn('仅供内部', str(result.content))

    def test_only_declared_target_receives_credentials(self) -> None:
        """模拟后端决定拒绝内容，混合批次中的普通函数仍只收到业务参数。"""
        seen: list[str | None] = []

        @credential_tool
        def lookup(key: str, *, auth: str | None) -> str:
            """模拟读取某项，返回可辨认的后端反馈。"""
            seen.append(auth)
            return key if auth == '允许' else '由后端拒绝'

        tools = ToolAdapter([echo, lookup])
        calls = [
            ToolCall('a', 'lookup', {'key': '甲'}),
            ToolCall('b', 'lookup', {'key': '乙'}),
            ToolCall('c', 'lookup', {'key': '丙'}),
            ToolCall('d', 'echo', {'value': '丁'}),
            ToolCall('e', 'lookup', {'key': '戊', 'auth': '允许'}),
        ]
        credentials = {'a': '允许', 'c': '过期', 'd': '不应转交'}
        result = tools.execute_tool_calls(calls, auth=credentials)
        self.assertEqual(seen, ['允许', None, '过期'])
        self.assertEqual([r.content for r in result[:4]], ['甲', '由后端拒绝', '由后端拒绝', '丁'])
        self.assertEqual(result[4].content['error']['code'], 'INVALID_TOOL_ARGUMENTS')
        self.assertNotIn('auth', tools.snapshot().schemas()['lookup']['properties'])
        with self.assertRaisesRegex(ValueError, '调用 ID'):
            tools.execute_tool_calls(calls, auth='不可广播')
