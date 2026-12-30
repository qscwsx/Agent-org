'''用隔离目录和固定回放核对职责迁移。示例 python -m unittest test_tool_scope。'''

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from agent_org.host import Host
from sandbox_catalog import SANDBOX_NAMES
from agent_org.harness.context.messages import ToolCall, ToolMessage, UserMessage
from agent_org.harness.session import ConversationSession, SessionStateError
from agent_org.harness.capabilities.tools.batch import BatchInput
from agent_org.harness.capabilities.tools.contracts import SkillSpec, ToolSpec
from agent_org.harness.plugin_session import ToolPluginSession
from agent_org.harness.capabilities.tools.plugins import (
    ToolContribution,
    ToolPluginContext,
    ToolPluginManifest,
    ToolPluginRegistration,
    ToolPluginRegistry,
)
from agent_org.harness.capabilities.tools.validation import (
    ToolFormatRecoveryExhausted,
    validate_call,
)
from test_shared_tools import echo
from test_skill_delivery import SkillReplay


class ToolScopeTest(TestCase):
    '''各用例独占宿主与记录。例如 test_explicit_scope 用同一个调用号检验隔离。'''

    def setUp(self) -> None:
        '''创建报价作用域。例如 self.worker.scope 可用于签发本步快照。'''
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path: Path = Path(directory.name) / '会话.jsonl'
        self.host: Host = Host(sandbox_directory=None)
        self.addCleanup(self.host.close)
        self.worker = self.host.open_worker('报价')
        self.scope = self.worker.scope

    def test_worker_owns_tool_changes(self) -> None:
        '''仅 Worker 提供私有工具变更入口。例如报价撤销 echo 后，纪要仍能调用同名工具。'''
        self.assertFalse(hasattr(self.host.tools, 'register_tools'))
        self.assertFalse(hasattr(self.host.tools, 'replace_tool_set'))
        notes = self.host.open_worker('纪要')
        remove = self.worker.register_tools([echo])
        spec = ToolSpec('remote.echo', echo)
        notes.replace_tool_set([], [spec])
        snapshot = self.host.tools.snapshot(state=notes)
        remove()
        self.assertNotIn('echo', self.host.tools.snapshot(state=self.worker).schemas())
        call = ToolCall('纪要调用', 'echo', {'value': '草稿'})
        result, = self.host.tools.execute_tool_calls([call], state=notes, snapshot=snapshot)
        self.assertEqual(result.content, '草稿')
        notes.replace_tool_set([spec], [])
        self.assertNotIn('echo', self.host.tools.snapshot(state=notes).schemas())

    def test_explicit_scope(self) -> None:
        '''Worker 注册后按作用域调用。错用快照或双重指定作用域时应拒绝。'''
        other = self.host.open_worker('纪要').scope
        remove = self.worker.register_tools([echo])
        call = ToolCall('相同编号', 'echo', {'value': '含税'})
        snapshot = self.host.tools.snapshot(scope=self.scope, selection=['echo'])
        (result,) = self.host.tools.execute_tool_calls([call], state=self.worker, snapshot=snapshot)
        self.assertEqual(result.content, '含税')
        self.assertNotIn('echo', self.host.tools.snapshot(scope=other).schemas())
        with self.assertRaisesRegex(ValueError, 'TOOL_SNAPSHOT_OWNER_MISMATCH'):
            self.host.tools.execute_tool_calls([call], scope=other, snapshot=snapshot)
        with self.assertRaises(TypeError):
            self.host.tools.snapshot(state=self.worker, scope=other)
        remove()
        self.worker.register_tools([echo])
        (stale,) = self.host.tools.execute_tool_calls([call], scope=self.scope, snapshot=snapshot)
        self.assertFalse(stale.content['success'])
        self.host.close_worker(other.context)
        with self.assertRaisesRegex(ValueError, 'WORKER_SCOPE'):
            self.host.tools.snapshot(scope=other)
        self.assertIn('echo', self.host.tools.snapshot(scope=self.scope).schemas())

    def test_selection_and_permanent_limit(self) -> None:
        '''只选一步不能改变长期范围。替换定义后也要遵守宿主已收紧的范围。'''
        spec = ToolSpec('remote.echo', echo)
        self.worker.replace_tool_set([], [spec])
        selected = self.host.tools.snapshot(scope=self.scope, selection=['echo'])
        self.assertEqual(set(selected.schemas()), {'echo'})
        self.assertIn('skill', self.host.tools.snapshot(scope=self.scope).schemas())
        self.worker.restrict_tools(['skill'])
        self.worker.replace_tool_set([spec], [spec])
        limited = self.host.tools.snapshot(scope=self.scope, selection=['echo'])
        self.assertEqual(limited.schemas(), {})

    def test_switches_do_not_activate_skills(self) -> None:
        '''兼容开关不覆盖插件选择，关闭加载器后只允许宿主显式预加载。'''
        self.worker.register_skills([SkillSpec('tax', '报价口径', '核对税率', (echo,))])
        self.worker.configure_plugins({'builtin.view_image': False, 'builtin.skills': False})
        self.assertEqual(self.worker.active_skill_ids, set())
        self.assertEqual(set(self.host.tools.snapshot(scope=self.scope).schemas()),
                         set(SANDBOX_NAMES))
        self.worker.configure_tools({'echo': False})
        self.assertEqual(set(self.host.tools.snapshot(scope=self.scope).schemas()),
                         set(SANDBOX_NAMES))
        self.worker.configure_tools({'echo': True})
        self.worker.on_skill_read('tax')
        self.assertEqual(set(self.host.tools.snapshot(scope=self.scope).schemas()),
                         {'echo', *SANDBOX_NAMES})

    def test_catalog_preview_and_rollback(self) -> None:
        '''缺依赖时回滚并保留原步骤。合法的目录试算也不能使已发出的快照失效。'''
        spec = ToolSpec('host.echo', echo, requires_tools=('view_image',))
        self.worker.register_tools([spec])
        with self.worker.turn(lambda: None):
            old = self.host.tools.snapshot(scope=self.scope)
            with self.assertRaisesRegex(ValueError, 'TOOL_DEPENDENCY_MISSING'):
                self.worker.configure_plugins({'builtin.view_image': False})
            self.assertIn('view_image', self.worker.validate_catalog().schemas())
            self.assertEqual(old.step_id, self.scope.step_id)
            self.assertEqual(old.registrations, self.worker.validate_catalog().registrations)
            call = ToolCall('原调用', 'echo', {'value': '保留'})
            (result,) = self.host.tools.execute_tool_calls([call], scope=self.scope, snapshot=old)
            self.assertEqual(result.content, '保留')

    def test_independent_calls_survive_registration_changes(self) -> None:
        """同一函数重挂后拒绝旧请求及其间接依赖，独立调用仍可执行。"""
        def source() -> str:
            """提供数据源。"""
            return 'source'

        def subtotal() -> int:
            """模拟依赖数据源的小计。"""
            return 1

        def total() -> int:
            """模拟依赖小计的总计。"""
            return 2

        remove = self.worker.register_tools([source])
        self.worker.register_tools([
            ToolSpec('host.subtotal', subtotal, requires_tools=('source',)),
            ToolSpec('host.total', total, requires_tools=('subtotal',)),
            echo,
        ])
        calls = [
            ToolCall('1', 'source', {}),
            ToolCall('2', 'total', {}),
            ToolCall('3', 'echo', {'value': '不变'}),
        ]
        tools = self.host.tools
        with self.worker.turn(lambda: None):
            snap = tools.snapshot(scope=self.scope)
            with tools.before_tool_batch(calls, scope=self.scope, snapshot=snap) as dispatch:
                remove()
                self.worker.register_tools([source])
                first, dependent, other = dispatch()
            for message in (first, dependent):
                self.assertEqual(message.content['error']['code'], 'TOOL_REVOKED')
            self.assertEqual(other.content, '不变')
            fresh = tools.snapshot(scope=self.scope)
            result = tools.execute_tool_calls(calls, scope=self.scope, snapshot=fresh)
            self.assertEqual([message.content for message in result], ['source', 2, '不变'])

    def test_retained_entry_and_unrelated_hook(self) -> None:
        """切换远端选择、移除无关钩子及禁用其他工具均不撤销保留项。"""
        def extra() -> int:
            """独立工具。"""
            return 1

        @contextmanager
        def prepare(batch: BatchInput) -> Iterator[None]:
            """卸载的处理器不应执行。"""
            self.fail('过期的处理器不应进入准备')
            yield None

        retained = ToolSpec('remote.echo', echo)
        removed = ToolSpec('remote.extra', extra)
        self.worker.replace_tool_set([], [removed, retained])
        detach = self.worker.add_batch_hook({'remote.extra'}, prepare)
        tools = self.host.tools
        snap = tools.snapshot(scope=self.scope)
        detach()
        self.worker.replace_tool_set([removed, retained], [retained])
        self.worker.configure_plugins({'builtin.view_image': False})
        calls = [ToolCall('1', 'extra', {}), ToolCall('2', 'echo', {'value': '保留'})]
        first, second = tools.execute_tool_calls(calls, scope=self.scope, snapshot=snap)
        self.assertEqual(first.content['error']['code'], 'TOOL_REVOKED')
        self.assertEqual(second.content, '保留')

    def test_plugin_session(self) -> None:
        '''插件会话负责装配和撤销。示例，卸载后已发出的快照不能调用已卸载的函数。'''

        def create(context: ToolPluginContext, config: dict[str, object]) -> ToolContribution:
            '''模拟插件工厂。例如 create(context, {}) 返回单个回显工具。'''
            return ToolContribution(tools=(echo,))

        registry = ToolPluginRegistry()
        manifest = ToolPluginManifest('quote.echo', '回显', '回显报价内容')
        registry.register(ToolPluginRegistration(manifest, create))
        plugins = ToolPluginSession(registry)
        self.addCleanup(plugins.close)
        with plugins.mount([{'id': manifest.id}], {}):
            detach = plugins.attach(self.host.tools, state=self.worker)
            snapshot = self.host.tools.snapshot(scope=self.scope)
            self.assertIn('echo', snapshot.schemas())
            detach()
            self.assertNotIn('echo', self.host.tools.snapshot(scope=self.scope).schemas())
            (result,) = self.host.tools.execute_tool_calls(
                [ToolCall('旧', 'echo', {'value': '未执行'})],
                scope=self.scope,
                snapshot=snapshot,
            )
            self.assertFalse(result.content['success'])

    def test_retry_private_plugin_detach(self) -> None:
        """旧工厂拒绝停用时保留 Skill 与工具，下一次撤销仍能释放。"""
        blocked = True

        def check() -> None:
            if blocked:
                raise ValueError('拒绝停用')

        def create(context: ToolPluginContext, config: dict[str, object]) -> ToolContribution:
            return ToolContribution(
                tools=(echo,), skills=(SkillSpec('tax', '税费', '核对税率'),), before_disable=check,
            )

        registry = ToolPluginRegistry()
        manifest = ToolPluginManifest('quote.echo', '回显', '回显报价内容')
        registry.register(ToolPluginRegistration(manifest, create))
        plugins = ToolPluginSession(registry)
        self.addCleanup(plugins.close)
        with plugins.mount([{'id': manifest.id}], {}):
            detach = plugins.attach(self.host.tools, state=self.worker)
        with self.assertRaisesRegex(ValueError, '拒绝停用'):
            detach()
        self.assertEqual(self.worker.read_skill('tax'), '核对税率')
        self.assertIn('echo', self.host.tools.snapshot(scope=self.scope).schemas())
        blocked = False
        detach()
        self.assertNotIn('echo', self.host.tools.snapshot(scope=self.scope).schemas())
        self.assertNotIn('tax', self.worker.active_skill_ids)

    def test_directory_skill(self) -> None:
        '''读取临时目录 Skill。示例，报价激活后仍应与纪要的激活状态相互独立。'''
        folder = self.path.parent / 'skills' / 'quote'
        folder.mkdir(parents=True)
        manifest = {
            'id': 'quote',
            'name': '报价',
            'description': '核对税率',
            'skill': 'guide.md',
        }
        (folder / 'plugin.json').write_text(json.dumps(manifest), encoding='utf-8')
        (folder / 'guide.md').write_text('按含税价核对。', encoding='utf-8')
        host = Host(sandbox_directory=None, skills_directory=folder.parent)
        self.addCleanup(host.close)
        quote = host.open_worker('报价')
        notes = host.open_worker('纪要')
        self.assertEqual(quote.read_skill('quote'), '按含税价核对。')
        located = quote.read_skill('quote', include_location=True)
        self.assertIn(str((folder / 'guide.md').resolve()), located)
        self.assertIn(f'基础目录：{folder.resolve()}', located)
        self.assertIn('<skill_instructions>\n按含税价核对。\n</skill_instructions>', located)
        self.assertEqual(quote.active_skill_ids, {'quote'})
        self.assertFalse(notes.active_skill_ids)

    def test_single_validation_and_format_recovery(self) -> None:
        '''同一合法调用只做一次格式校验，缺参不进入前置钩子，下一步可纠错。'''
        prepared: list[str] = []

        @contextmanager
        def prepare(batch: BatchInput) -> Iterator[None]:
            '''记录钩子收到的原始编号。例如 prepare(batch) 只看到合法调用。'''
            prepared.extend(call.id for call in batch.calls)
            yield

        self.worker.register_tools([echo])
        self.scope.add_batch_hook(['host.echo'], prepare)
        replay = SkillReplay(
            [
                ToolCall('缺参', 'echo', {'purpose': '核实'}),
                ToolCall('纠正', 'echo', {'purpose': '核实', 'value': '含税'}),
                None,
            ]
        )
        session = ConversationSession('报价', self.path)
        target = 'agent_org.harness.capabilities.tools.contracts.validate_call'
        with patch(target, wraps=validate_call) as check:
            session.run(
                '开始', model=replay, adapter=self.host.tools, state=self.worker, cancel_event=Event()
            )
        self.assertEqual(check.call_count, 2)
        self.assertEqual(prepared, ['纠正'])
        error = replay.requests[1][-1]['content']['error']
        self.assertEqual(error['recovery']['rejected_rounds'], 1)
        self.assertEqual(replay.requests[2][-1]['content'], '含税')

    def test_cancelled_invalid_call_does_not_exhaust_recovery(self) -> None:
        """第二轮缺参时取消，核对会话按中断收尾，取消回执不带纠错提示。"""
        self.worker.register_tools([echo])
        session = ConversationSession('报价', self.path)
        replay = SkillReplay([
            ToolCall('首次缺参', 'echo', {'purpose': '核实'}),
            ToolCall('取消时缺参', 'echo', {'purpose': '核实'}),
        ])

        def cancel_second(event: dict[str, object]) -> None:
            """在第二次工具调用开始后、派发前请求取消。"""
            if event['type'] == 'tool_start' and len(replay.requests) == 2:
                session.request_cancel()

        with patch.dict(os.environ, {'PA_TOOL_FORMAT_RETRY_LIMIT': '2'}):
            reply = session.run(
                '开始', model=replay, adapter=self.host.tools, state=self.worker,
                cancel_event=Event(), on_event=cancel_second,
            )
        self.assertEqual(reply.finish_reason, 'interrupted')
        checkpoint = json.loads(self.path.with_suffix('.checkpoint.json').read_text('utf-8'))
        self.assertEqual(checkpoint['status'], 'interrupted')
        first, second = [m for m in checkpoint['messages'] if m['role'] == 'tool']
        self.assertEqual(first['content']['error']['recovery']['rejected_rounds'], 1)
        self.assertEqual(second['tool_call_id'], '取消时缺参')
        self.assertEqual(second['content']['error']['code'], 'TASK_CANCELLED')
        self.assertNotIn('recovery', second['content']['error'])

    def test_cancel_during_batch_keeps_earlier_format_rejection(self) -> None:
        """同批两项缺参，中间的工具触发取消，只统计已返回的格式拒绝。"""
        stop = Event()

        def cancel_rest() -> str:
            """取消后续派发，当前调用正常返回。"""
            stop.set()
            return '已请求取消'

        self.worker.register_tools([echo, cancel_rest])
        calls = [
            ToolCall('已拒绝', 'echo', {}),
            ToolCall('中断', 'cancel_rest', {}),
            ToolCall('已取消', 'echo', {}),
        ]
        invalid_ids: set[str] = set()
        with self.host.tools.before_tool_batch(
            calls, state=self.worker, snapshot=self.host.tools.snapshot(state=self.worker),
            parallel=False, cancelled=stop.is_set, invalid_ids=invalid_ids,
        ) as dispatch:
            self.assertFalse(invalid_ids)
            first, middle, last = dispatch()
        self.assertEqual(first.content['error']['code'], 'INVALID_TOOL_ARGUMENTS')
        self.assertEqual(middle.content, '已请求取消')
        self.assertEqual(last.content['error']['code'], 'TASK_CANCELLED')
        self.assertEqual(invalid_ids, {'已拒绝'})

    def test_format_recovery_still_stops_on_actual_rejections(self) -> None:
        """连续两轮缺参且未取消时，达到上限仍保存拒绝回执并抛出异常。"""
        self.worker.register_tools([echo])
        replay = SkillReplay([
            ToolCall('首次缺参', 'echo', {'purpose': '核实'}),
            ToolCall('再次缺参', 'echo', {'purpose': '核实'}),
        ])
        with patch.dict(os.environ, {'PA_TOOL_FORMAT_RETRY_LIMIT': '2'}):
            with self.assertRaises(ToolFormatRecoveryExhausted):
                ConversationSession('报价', self.path).run(
                    '开始', model=replay, adapter=self.host.tools, state=self.worker,
                    cancel_event=Event(),
                )
        checkpoint = json.loads(self.path.with_suffix('.checkpoint.json').read_text('utf-8'))
        self.assertEqual(checkpoint['status'], 'failed')
        recovery = checkpoint['messages'][-1]['content']['error']['recovery']
        self.assertEqual(recovery, {'rejected_rounds': 2, 'limit': 2, 'action': 'stop'})

    def test_history_owner_before_first_reply(self) -> None:
        '''第一条模型回复前检查归属。例如运行期间捕获的历史不能交给纪要 Worker。'''
        seen: list[str] = []

        def inspect(event: dict[str, object]) -> None:
            '''在首次模型事件读取已持久化的 Worker 身份。'''
            if not seen and self.path.exists():
                checkpoint = self.path.with_suffix('.checkpoint.json')
                saved = json.loads(checkpoint.read_text(encoding='utf-8'))
                seen.append(saved['worker_id'])
                self.assertEqual(saved['status'], 'running')
                restarted = Host(sandbox_directory=None)
                self.addCleanup(restarted.close)
                with self.assertRaises(SessionStateError):
                    ConversationSession.restore(
                        '纪要',
                        self.path,
                        adapter=restarted.tools,
                        state=restarted.open_worker('纪要'),
                    )

        ConversationSession('报价', self.path).run(
            '报价专用',
            model=SkillReplay([None]),
            adapter=self.host.tools,
            state=self.worker,
            cancel_event=Event(),
            on_event=inspect,
        )
        self.assertEqual(seen, ['报价'])

    def test_stale_session_cannot_commit(self) -> None:
        '''同一路径两个实例顺序写入。第二个实例应在模型请求之前发现进度过期。'''
        session = ConversationSession('报价', self.path)
        session.run(
            '第一轮',
            model=SkillReplay([None]),
            adapter=self.host.tools,
            state=self.worker,
            cancel_event=Event(),
        )
        old = ConversationSession.restore(
            '报价', self.path, adapter=self.host.tools, state=self.worker
        )
        session.run('第二轮', model=SkillReplay([None]), adapter=self.host.tools, cancel_event=Event())
        replay = SkillReplay([None])
        with self.assertRaises(SessionStateError):
            old.run('第三轮', model=replay, adapter=self.host.tools, cancel_event=Event())
        self.assertEqual(replay.requests, [])
        restored = ConversationSession.restore('报价', self.path)
        inputs = [m.content for m in restored.history if isinstance(m, UserMessage)]
        self.assertEqual(inputs, ['第一轮', '第二轮'])

    def test_result_before_notification(self) -> None:
        '''模拟界面断连，成功回执仍须原样保存，监听器持有的副本不能修改历史。'''

        def submit() -> dict[str, str]:
            '''模拟正常提交。例如 submit() 返回本地回执。'''
            return {'receipt': 'ok'}

        def disconnect(event: dict[str, object]) -> None:
            '''模拟界面修改自己的数据并在 tool_end 抛错。'''
            if event['type'] == 'tool_end':
                output = event['output']
                assert isinstance(output, dict)
                output.clear()
                raise ConnectionError('界面断开')

        self.worker.register_tools([submit])
        replay = SkillReplay([ToolCall('已提交', 'submit', {'purpose': '模拟提交'}), None])
        with self.assertRaises(ConnectionError):
            ConversationSession('报价', self.path).run(
                '提交',
                model=replay,
                adapter=self.host.tools,
                state=self.worker,
                cancel_event=Event(),
                on_event=disconnect,
            )
        restored = ConversationSession.restore('报价', self.path)
        receipts = [m.content for m in restored.history if isinstance(m, ToolMessage)]
        self.assertEqual(receipts, [{'receipt': 'ok'}])
