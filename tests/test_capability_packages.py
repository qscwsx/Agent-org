"""用临时 Office 目录和内存工厂验证公共装配、授权、快照和卸载。"""
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from agent_org.harness.capabilities.tools import (
    loading, SkillSpec, ToolContribution, ToolPluginContext,
)
from agent_org.harness.context.messages import ToolCall
from agent_org.harness.session import ConversationSession
from agent_org.host import Host
from test_skill_delivery import SkillReplay


def read_excel() -> str:
    """读取模拟表格。"""
    return '读取'


def write_excel() -> str:
    """写入模拟表格。"""
    return '写入'


def list_sheets() -> str:
    """列出模拟表格。"""
    return '列表'


def wrap(function: Callable) -> Callable:
    """为单个作用域增加包装。"""
    @wraps(function)
    def guarded(**fields: object) -> str:
        return '本地' + function(**fields)
    return guarded


MANIFEST = """id: office
name: Office
description: 处理表格
skills:
  finance:
    tools: [read_excel]
  excel:
    tools: [read_excel, write_excel]
  guide:
    tools: []
"""


class PackageTest(TestCase):
    """在受控目录模拟同一插件的三种绑定。"""

    def setUp(self) -> None:
        self.root: Path = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(loading, 'CAPABILITIES_ROOT', self.root))
        self.folder: Path = self.root / 'plugins/office'
        for name in ('finance', 'excel', 'guide', 'other'):
            directory = self.folder / 'skills' / name
            directory.mkdir(parents=True)
            (directory / 'SKILL.md').write_text('# ' + name, encoding='utf-8')
        standalone = self.root / 'skills/quote'
        standalone.mkdir(parents=True)
        (standalone / 'SKILL.md').write_text('# 报价', encoding='utf-8')
        self.manifest: Path = self.folder / 'plugin.yaml'
        self.manifest.write_text(MANIFEST, encoding='utf-8')
        self.events: list[str] = []
        self.deny: bool = False

    def create(self, context: ToolPluginContext) -> ToolContribution:
        """模拟共享资源及一次可拒绝的停用检查。"""
        self.events.append('装配')
        context.own(self.events, close=lambda: self.events.append('释放'))

        def check() -> None:
            if self.deny:
                raise ValueError('仍在使用')

        return ToolContribution(tools=(read_excel, write_excel, list_sheets), before_disable=check)

    def host(self) -> Host:
        return Host(sandbox_directory=None, plugin_factories={'office': self.create})

    def test_projection_and_isolation(self) -> None:
        with self.host() as host:
            a = host.open_worker(
                '财务', allowed_skills=(), allowed_plugins={'office'}, allowed_builtins={'skill'},
            )
            b = host.open_worker('纪要', allowed_plugins=(), allowed_builtins=())
            self.assertEqual(self.events, ['装配'])
            self.assertEqual(set(a.plugin_details()), {'office'})
            self.assertEqual(b.plugin_details(), {})
            self.assertFalse(a.active_skill_ids)
            self.assertEqual(set(host.tools.snapshot(state=a).schemas()), {'skill'})
            self.assertEqual(host.tools.snapshot(state=b).schemas(), {})
            self.assertEqual(host.tools.snapshot(state=b).catalog, (('quote', '报价'),))
            b.configure_plugins({'office': True, 'builtin.skills': True})
            with self.assertRaisesRegex(ValueError, 'SKILL_DISABLED'):
                b.get_skill_path('office/finance')
            with self.assertRaisesRegex(ValueError, 'SKILL_DISABLED'):
                b.read_skill('office/excel')
            with self.assertRaisesRegex(ValueError, 'SKILL_DISABLED'):
                a.read_skill('quote')
            old = host.tools.snapshot(state=a)
            for call in (
                ToolCall('未知', 'list_sheets', {}),
                ToolCall('越权', 'skill', {'name': 'office/excel', 'tools': ['write_excel']}),
            ):
                result, = host.tools.execute_tool_calls([call], state=a, snapshot=old)
                self.assertFalse(result.content['success'])
            self.assertFalse(a.active_skill_ids)
            for name in ('guide', 'other'):
                a.read_skill('office/' + name)
                self.assertEqual(host.tools.snapshot(state=a).schemas(), old.schemas())
            a.read_skill('office/finance')
            self.assertEqual(set(host.tools.snapshot(state=a).schemas()), {'skill', 'read_excel'})
            call = ToolCall('过期', 'read_excel', {})
            result, = host.tools.execute_tool_calls([call], state=a, snapshot=old)
            self.assertFalse(result.content['success'])
            a.read_skill('office/excel')
            a.read_skill('office/excel')
            self.assertEqual(
                set(host.tools.snapshot(state=a).schemas()), {'skill', 'read_excel', 'write_excel'},
            )
            selected = host.tools.snapshot(state=a, selection={'read_excel', 'list_sheets'})
            self.assertEqual(set(selected.schemas()), {'read_excel'})
            self.assertFalse(b.active_skill_ids)
            self.assertEqual(self.events, ['装配'])
        self.assertEqual(self.events, ['装配', '释放'])

    def test_protocol_and_restore(self) -> None:
        with self.host() as host:
            a = host.open_worker('报价', allowed_builtins={'skill'})
            model = SkillReplay([
                ToolCall('财务', 'skill', {'name': 'office/finance'}),
                ToolCall('说明', 'skill', {'name': 'office/guide'}),
                ToolCall('分析', 'skill', {'name': 'office/excel'}), None,
            ])
            session = ConversationSession('报价', self.root / 'history.jsonl')
            session.run('核对', adapter=host.tools, state=a, model=model, cancel_event=Event())
            self.assertEqual([set(row) for row in model.schemas], [
                {'skill'}, {'skill', 'read_excel'}, {'skill', 'read_excel'},
                {'skill', 'read_excel', 'write_excel'},
            ])
            host.close_worker(a)
            a = host.open_worker('报价', allowed_builtins={'skill'})
            session = ConversationSession.restore('报价', session.output_path)
            model = SkillReplay([None])
            session.run('继续', adapter=host.tools, state=a, model=model, cancel_event=Event())
            self.assertEqual(set(model.schemas[0]), {'skill'})

    def test_resource_shutdown_order(self) -> None:
        """共享工厂只装配一次，停用后先取消再逆序释放，宿主关闭不重复回收。"""
        def create(context: ToolPluginContext) -> ToolContribution:
            self.events.append('创建')
            context.own(
                self.events, close=lambda: self.events.append('关闭连接'),
                request_cancel=lambda: self.events.append('取消请求'),
            )
            context.own(self.events, close=lambda: self.events.append('释放结果'))
            return ToolContribution(tools=(read_excel, write_excel))

        with Host(sandbox_directory=None, plugin_factories={'office': create}) as host:
            a = host.open_worker('甲')
            b = host.open_worker('乙')
            a.read_skill('office/finance')
            b.read_skill('office/excel')
            host.close_worker(a)
            self.assertEqual(self.events, ['创建'])
            host.capabilities.unload_plugin('office')
        self.assertEqual(self.events, ['创建', '取消请求', '释放结果', '关闭连接'])

    def test_revoke_and_retry(self) -> None:
        with self.host() as host:
            a = host.open_worker('甲')
            b = host.open_worker('乙')
            for state in (a, b):
                state.read_skill('office/finance')
            a.configure_plugins({'office': False})
            a.configure_plugins({'office': True})
            self.assertNotIn('read_excel', host.tools.snapshot(state=a).schemas())
            a.read_skill('office/finance')
            snap = host.tools.snapshot(state=b)
            self.deny = True
            with self.assertRaisesRegex(ValueError, '仍在使用'):
                host.capabilities.unload_plugin('office')
            self.assertEqual(self.events, ['装配'])
            call = ToolCall('旧', 'read_excel', {})
            result, = host.tools.execute_tool_calls([call], state=b, snapshot=snap)
            self.assertEqual(result.content, '读取')
            self.deny = False
            host.capabilities.unload_plugin('office')
            self.assertEqual(self.events, ['装配', '释放'])
            for state in (a, b):
                self.assertFalse(state.active_skill_ids)
                self.assertEqual(state.plugin_details(), {})
                self.assertNotIn('read_excel', host.tools.snapshot(state=state).schemas())
            result, = host.tools.execute_tool_calls([call], state=b, snapshot=snap)
            self.assertFalse(result.content['success'])

    def test_retired_id_cannot_activate_new_content(self) -> None:
        with self.host() as host:
            state = host.open_worker('甲')
            state.read_skill('office/finance')
            host.capabilities.unload_plugin('office')
            state.register_skills([SkillSpec('office/finance', '新说明', '新内容')])
            self.assertFalse(state.active_skill_ids)
            self.assertEqual(state.read_skill('office/finance'), '新内容')

    def test_duplicate_manifest_and_tool(self) -> None:
        self.manifest.write_text(MANIFEST + 'id: shadow\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'DUPLICATE_PLUGIN_KEY'):
            self.host()
        self.assertEqual(self.events, [])
        self.manifest.write_text(MANIFEST, encoding='utf-8')
        other = self.root / 'plugins/second'
        other.mkdir()
        (other / 'plugin.yaml').write_text(
            'id: second\nname: 第二个插件\ndescription: 重名测试\n', encoding='utf-8',
        )
        with self.assertRaisesRegex(ValueError, 'Duplicate tool name'):
            Host(
                sandbox_directory=None,
                plugin_factories={'office': self.create, 'second': self.create},
            )
        self.assertEqual(self.events, ['装配', '装配', '释放', '释放'])

    def test_failed_read_and_binding(self) -> None:
        with self.host() as host:
            state = host.open_worker('甲')
            path = state.get_skill_path('office/finance')
            path.write_text('', encoding='utf-8')
            with self.assertRaises(ValueError):
                state.read_skill('office/finance')
            self.assertFalse(state.active_skill_ids)
            path.write_text('读取模拟文件', encoding='utf-8')
            state.read_skill('office/finance')
            path.write_text('', encoding='utf-8')
            with self.assertRaises(ValueError):
                state.read_skill('office/finance')
            self.assertEqual(state.active_skill_ids, {'office/finance'})
        for original, bad in [('finance:', 'missing:'), ('read_excel', 'unknown')]:
            self.events.clear()
            self.manifest.write_text(MANIFEST.replace(original, bad), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'UNKNOWN_PLUGIN'):
                self.host()
            self.assertEqual(self.events, ['装配', '释放'])
        self.manifest.write_text(MANIFEST, encoding='utf-8')
        with self.host() as host:
            self.assertIn('office', host.capabilities.plugins.entries)
        (self.folder / 'plugin.json').write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'AMBIGUOUS_PLUGIN_MANIFEST'):
            self.host()

    def test_inflight_unload(self) -> None:
        started, resume = Event(), Event()

        def read_excel() -> str:
            """阻塞模拟工具以验证卸载时机。"""
            started.set()
            resume.wait(5)
            return '完成'

        def create(context: ToolPluginContext) -> ToolContribution:
            return ToolContribution(tools=(read_excel, write_excel))

        with Host(sandbox_directory=None, plugin_factories={'office': create}) as host:
            state = host.open_worker('报价')
            state.read_skill('office/finance')
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(
                    host.tools.execute_tool_calls, [ToolCall('1', 'read_excel', {})], state=state,
                )
                try:
                    self.assertTrue(started.wait(3))
                    with self.assertRaisesRegex(ValueError, 'PLUGIN_BUSY'):
                        host.capabilities.unload_plugin('office')
                finally:
                    resume.set()
                self.assertEqual(future.result()[0].content, '完成')
            host.capabilities.unload_plugin('office')


class SnapshotTest(TestCase):
    """跨三个作用域核对登记身份、局部版本及包装后的撤销。"""

    def test_common_revoke_and_replacement(self) -> None:
        with Host(sandbox_directory=None, functions=[write_excel]) as host:
            registry = host.capabilities.registry
            remove = registry.register([read_excel])
            a, b, c = (host.open_worker(key) for key in '甲乙丙')
            states = (a, b, c)
            old = [host.tools.snapshot(state=state) for state in states]
            a.configure_tools({'read_excel': False})
            a.configure_tools({'read_excel': True})
            c.restrict_tools({'read_excel'}, transform=wrap)
            call = ToolCall('读', 'read_excel', {})
            for state, snapshot in zip(states, old):
                self.assertNotIn('read_excel', state.registry._entries)
                result, = host.tools.execute_tool_calls([call], state=state, snapshot=snapshot)
                if state is b:
                    self.assertEqual(result.content, '读取')
                else:
                    self.assertFalse(result.content['success'])
            result, = host.tools.execute_tool_calls(
                [ToolCall('写', 'write_excel', {})], state=a, snapshot=old[0],
            )
            self.assertEqual(result.content, '写入')
            current = [host.tools.snapshot(state=state) for state in states]
            result, = host.tools.execute_tool_calls([call], state=c, snapshot=current[-1])
            self.assertEqual(result.content, '本地读取')
            remove()
            for state in states:
                self.assertNotIn('read_excel', host.tools.snapshot(state=state).schemas())
            registry.register([read_excel])
            for state, snapshot in zip(states, current):
                result, = host.tools.execute_tool_calls([call], state=state, snapshot=snapshot)
                self.assertFalse(result.content['success'])
