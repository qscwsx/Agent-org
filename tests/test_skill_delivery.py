'''使用隔离 Worker 和模型回放验证 Skill 正文交付。示例：运行 unittest 的 test_skill_delivery。'''

from collections.abc import Iterator
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase

from agent_org.host import Host
from agent_org.harness.context.history import MessageHistory
from agent_org.harness.context.messages import (
    AssistantMessage, SystemMessage, ToolCall, ToolMessage, UserMessage,
)
from agent_org.harness.model.protocols.common import Chunk
from agent_org.harness.session import ConversationSession
from agent_org.harness.capabilities.tools.contracts import SkillSpec
from agent_org.harness.capabilities.tools.documentation import PROMPT_MARKER
from agent_org.harness.capabilities.tools.schema import function_to_tool
from test_sandbox_harness import _Replay


def lookup(label: str = '默认') -> str:
    '''返回指定标签。示例：lookup() 返回“默认”，用于检验可选参数的示例格式。'''
    return label


class SkillReplay(_Replay):
    '''逐请求保留工具定义。示例：SkillReplay([None]).stream(history) 回放结束帧。'''

    def __init__(self, steps: list[ToolCall | None], *, strict: bool = False) -> None:
        '''设置响应序列及示例格式。示例：SkillReplay([None], strict=True)。'''
        super().__init__(steps)
        self.strict_tools: bool = strict
        self.schemas: list[dict[str, dict[str, object]]] = []

    def stream(self, history: MessageHistory) -> Iterator[Chunk]:
        '''记录本步实际绑定的工具。示例：list(model.stream(history)) 可检查 model.schemas。'''
        self.schemas.append({f.__name__: function_to_tool(f) for f in self.functions})
        yield from super().stream(history)


class SkillDeliveryTest(TestCase):
    '''核对原始调用号、恢复和撤权。示例：运行 test_pure_skill 验证纯文档读取。'''

    def setUp(self) -> None:
        '''创建独立目录和适配器。示例：self.state.register_skills([skill])。'''
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal: Path = Path(directory.name) / 'skill.jsonl'
        self.host = Host(sandbox_directory=None)
        self.adapter = self.host.tools
        self.state = self.host.open_worker("报价")
        self.addCleanup(self.host.close)

    def test_pure_skill(self) -> None:
        '''纯文档只进入原工具结果。示例：加载前后比较完整系统消息及工具 Schema。'''
        body = '先核对报价。\n\n最后记录税费口径。'
        skill = SkillSpec('quote', '报价流程', body)
        self.state.register_skills([skill])
        call = ToolCall('read-1', 'skill', {'name': 'quote'})
        model = SkillReplay([call, None])
        session = ConversationSession('工作说明', self.journal)
        result = session.run('读取流程', adapter=self.adapter, state=self.state, model=model, cancel_event=Event())
        self.assertEqual(result.content, '完成')
        before, after = model.requests
        self.assertEqual(before[0], after[0])
        self.assertIn('quote：报价流程', before[0]['content'])
        self.assertNotIn(body, before[0]['content'])
        self.assertEqual(model.schemas[0], model.schemas[1])
        self.assertEqual(after[-1]['role'], 'tool')
        self.assertEqual(after[-1]['tool_call_id'], call.id)
        self.assertEqual(after[-1]['content'], body)

        # 新适配器从检查点恢复；模拟压缩后只剩系统消息和摘要，再由模型重读正文。
        restored = ConversationSession.restore('工作说明', self.journal)
        receipts = [msg.content for msg in restored.history if isinstance(msg, ToolMessage)]
        self.assertEqual(receipts, [body])
        restored.history.messages = [SystemMessage('工作说明'), UserMessage('摘要：报价待核对')]
        host = Host(sandbox_directory=None)
        adapter = host.tools
        self.addCleanup(host.close)
        state = host.open_worker("报价")
        state.register_skills([skill])
        reread = ToolCall('read-2', 'skill', call.arguments)
        model = SkillReplay([reread, None])
        restored.run('重读流程', adapter=adapter, state=state, model=model, cancel_event=Event())
        self.assertNotIn(body, str(model.requests[0]))
        self.assertEqual(model.requests[1][-1]['tool_call_id'], reread.id)
        self.assertEqual(model.requests[1][-1]['content'], body)

    def test_skill_only_reads_by_name(self) -> None:
        '''按名称精确匹配。例如大小写、首尾空格或旧查询指令均不能命中 quote。'''
        self.state.register_skills([SkillSpec('quote', '报价流程', '核对税率。', (lookup,))])
        snapshot = self.adapter.snapshot(state=self.state)
        for name in ('list all', '  LIST   ALL ', 'missing', 'Quote', ' quote '):
            with self.subTest(name=name):
                call = ToolCall('名称错误', 'skill', {'name': name})
                result, = self.adapter.execute_tool_calls([call], state=self.state)
                self.assertFalse(result.content['success'])
                message = result.content['error']['message']
                self.assertNotIn('list all', message.casefold())
                self.assertNotIn('报价流程', message)
                self.assertNotIn('核对税率', message)
                self.assertFalse(self.state.active_skill_ids)
        self.assertEqual(self.adapter.snapshot(state=self.state).schemas(), snapshot.schemas())
        read = ToolCall('读取', 'skill', {'name': 'quote'})
        result, = self.adapter.execute_tool_calls([read], state=self.state)
        self.assertEqual(result.content, '核对税率。')
        self.assertIn('lookup', self.adapter.snapshot(state=self.state).schemas())

    def test_examples_and_companion_tool(self) -> None:
        '''带工具的 Skill 按协议渲染并可重复读取。示例：严格格式将省略的 label 写为 null。'''
        body = ('核对标签。\n```tool-example\n'
                '{"tool":"lookup","intent":"查看标签","arguments":{"purpose":"核对标签"}}\n```')
        self.state.register_skills([SkillSpec('labels', '标签查询', body, (lookup,))])
        args = {'name': 'labels'}
        session = ConversationSession('工作说明', self.journal)
        previous = self.adapter.snapshot(state=self.state)
        for strict in (True, False):
            with self.subTest(strict=strict):
                call = ToolCall(f'read-{strict}', 'skill', args)
                use = ToolCall(f'use-{strict}', 'lookup', {'purpose': '执行查询', 'label': '报价'})
                model = SkillReplay([call, use, None], strict=strict)
                session.run('核对标签', adapter=self.adapter, state=self.state, model=model, cancel_event=Event())
                first, second, last = model.requests
                self.assertEqual(first[0], second[0])
                self.assertNotIn('核对标签。', second[0]['content'])
                self.assertIn('lookup', model.schemas[1])
                self.assertEqual(second[-1]['tool_call_id'], call.id)
                example = json.loads(second[-1]['content'].split('```json\n')[1].split('\n```')[0])
                expected = {'purpose': '核对标签', 'label': None} if strict else {'purpose': '核对标签'}
                self.assertEqual(example, expected)
                self.assertEqual(last[-1]['content'], '报价')
        self.assertNotIn('lookup', previous.schemas())
        self.assertEqual(self.state.active_skill_ids, {'labels'})

        # 已交付的正文保留在历史，停用后按旧快照发起的配套工具调用也须拒绝。
        issued = self.adapter.snapshot(state=self.state)
        self.state.configure_tools({'lookup': False})
        rejected, = self.adapter.execute_tool_calls([use], state=self.state, snapshot=issued)
        self.assertFalse(rejected.content['success'])
        restored = ConversationSession.restore('工作说明', self.journal)
        denied = SkillReplay([ToolCall('disabled', 'skill', args), None])
        restored.run('继续', adapter=self.adapter, state=self.state, model=denied, cancel_event=Event())
        self.assertNotIn('lookup', denied.schemas[0])
        self.assertFalse(denied.requests[1][-1]['content']['success'])
        self.assertFalse(ConversationSession.restore('工作说明', self.journal).active_skills)

    def test_legacy_checkpoint_with_later_receipt(self) -> None:
        '''模拟旧版系统消息和崩溃后的加载确认。示例：恢复后可重读，旧正文不会重新注入。'''
        body = '新的报价核对流程'
        self.state.register_skills([SkillSpec('quote', '报价流程', body)])
        session = ConversationSession('工作说明', self.journal)
        call = ToolCall('old-read', 'skill', {'query': 'quote', 'purpose': '查看报价流程'})
        session.history.messages = [
            SystemMessage('工作说明' + PROMPT_MARKER + '## 已加载 Skill：quote\n旧版报价正文'),
            UserMessage('查看报价流程'),
            AssistantMessage(tool_calls=[call], finish_reason='tool_calls'),
        ]
        session.checkpoint('interrupted')
        session.history.append_jsonl(self.journal, ToolMessage(call.id, 'Skill quote 已加载'))
        restored = ConversationSession.restore('工作说明', self.journal)
        self.assertEqual(restored.active_skills, {'quote'})
        model = SkillReplay([ToolCall('new-read', 'skill', {'name': 'quote'}), None])
        restored.run('再次查看', adapter=self.adapter, state=self.state, model=model, cancel_event=Event())
        self.assertNotIn('旧版报价正文', model.requests[0][0]['content'])
        self.assertEqual(model.requests[1][0], model.requests[0][0])
        self.assertEqual(model.requests[1][-1]['content'], body)

    def test_recover_name_after_checkpoint(self) -> None:
        '''崩溃后从新格式回执恢复。例如 name=quote 的成功回执恢复本轮已读集合。'''
        session = ConversationSession('工作说明', self.journal)
        call = ToolCall('读取', 'skill', {'name': 'quote'})
        session.history.messages = [
            SystemMessage('工作说明'),
            UserMessage('查看报价流程'),
            AssistantMessage(tool_calls=[call], finish_reason='tool_calls'),
        ]
        session.checkpoint('interrupted')
        session.history.append_jsonl(self.journal, ToolMessage(call.id, '核对税率。'))
        restored = ConversationSession.restore('工作说明', self.journal)
        self.assertEqual(restored.active_skills, {'quote'})

    def test_unavailable_example_rolls_back_activation(self) -> None:
        '''示例依赖本轮隐藏的工具时拒绝整次读取。示例：停用 view_image 后尝试激活 lookup。'''
        self.state.configure_plugins({'builtin.view_image': False})
        body = ('```tool-example\n{"tool":"view_image","intent":"查看图片",'
                '"arguments":{"path":"a.png"}}\n```')
        self.state.register_skills([SkillSpec('labels', '标签查询', body, (lookup,))])
        call = ToolCall('bad', 'skill', {'name': 'labels'})
        result, = self.adapter.execute_tool_calls([call], state=self.state)
        self.assertFalse(result.content['success'])
        self.assertNotIn('lookup', self.adapter.snapshot(state=self.state).schemas())
        self.assertFalse(self.state.active_skill_ids)
