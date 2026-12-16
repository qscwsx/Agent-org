'''用隔离的 Harness 目录检验技能发现、插件开关、实际资源路径和正文交付。'''

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from agent_org.harness.capabilities.tools import loading
from agent_org.harness.context.messages import ToolCall
from agent_org.harness.session import ConversationSession
from agent_org.host import Host
from test_skill_delivery import SkillReplay


class SkillCatalogTest(TestCase):
    '''临时目录代替真实能力目录。例如运行 test_catalog_and_location 验证模型看到的内容。'''

    def setUp(self) -> None:
        '''建立独立和插件技能。例如 office/quote 与独立的 quote 可以并存。'''
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / 'capabilities'
        self.enterContext(patch.object(loading, 'CAPABILITIES_ROOT', self.root))
        self.standalone = self.root / 'skills' / 'quote' / 'SKILL.md'
        self.standalone.parent.mkdir(parents=True)
        self.standalone.write_text('# 普通报价\n核对价格。', encoding='utf-8')
        self.plugin = self.root / 'plugins' / 'office'
        self.entry = self.plugin / 'skills' / 'quote' / 'SKILL.md'
        self.entry.parent.mkdir(parents=True)
        self.entry.write_text(
            '---\nname: quote\ndescription: "办公报价"\n---\n读取 references/rules.md。',
            encoding='utf-8',
        )
        manifest = {'id': 'office', 'name': '办公', 'description': '生成办公文档'}
        (self.plugin / 'plugin.json').write_text(json.dumps(manifest), encoding='utf-8')
        # 若索引阶段误把插件或 Skill 脚本当作工具导入，测试会立即失败。
        for path in (self.plugin / 'tools', self.entry.parent / 'scripts'):
            path.mkdir()
            (path / 'example.py').write_text("raise RuntimeError('意外导入')", encoding='utf-8')

    def test_catalog_and_location(self) -> None:
        '''系统提示词仅列名称与简介，按名称读取后才出现同名技能各自的真实位置。'''
        with Host(sandbox_directory=None) as host:
            worker = host.open_worker('报价')
            self.assertEqual(
                host.tools.snapshot(state=worker).catalog,
                (('quote', '普通报价'), ('office/quote', '办公报价')),
            )
            model = SkillReplay([
                ToolCall('独立', 'skill', {'name': 'quote'}),
                ToolCall('插件', 'skill', {'name': 'office/quote'}),
                None,
            ])
            session = ConversationSession('工作说明', self.root.parent / '回放.jsonl')
            session.run(
                '核对报价',
                adapter=host.tools,
                state=worker,
                model=model,
                cancel_event=Event(),
            )
            first, second, last = model.requests
            self.assertNotIn(str(self.root), str(first[0]['content']))
            self.assertNotIn('references/rules.md', first[0]['content'])
            self.assertEqual(first[0], last[0])
            self.assertEqual(model.schemas[0], model.schemas[-1])
            for result, path in ((second[-1], self.standalone), (last[-1], self.entry)):
                self.assertIn(f'技能文件：{path}', result['content'])
                self.assertIn(f'基础目录：{path.parent}', result['content'])
                # 按磁盘原文比较，避免文本模式把 Windows 的 CRLF 转成 LF。
                self.assertIn(path.read_bytes().decode('utf-8'), result['content'])

    def test_disabled_plugin_hides_its_skill(self) -> None:
        '''纪要禁用 office 后，按名称猜测也不能读取插件路径；独立 quote 仍可读。'''
        with Host(sandbox_directory=None) as host:
            notes = host.open_worker('纪要', plugins={'office': False})
            self.assertEqual(host.tools.snapshot(state=notes).catalog, (('quote', '普通报价'),))
            call = ToolCall('禁用', 'skill', {'name': 'office/quote'})
            denied, = host.tools.execute_tool_calls([call], state=notes)
            self.assertFalse(denied.content['success'])
            self.assertNotIn(str(self.plugin), denied.content['error']['message'])
            self.assertFalse(notes.active_skill_ids)
            self.assertIn('核对价格', notes.read_skill('quote'))

    def test_duplicate_name(self) -> None:
        '''不同目录声明同一名称时拒绝覆盖。例如另一个独立技能也声明 quote。'''
        other = self.root / 'skills' / 'second'
        other.mkdir()
        (other / 'SKILL.md').write_text('---\nname: quote\n---\n重复', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Duplicate Skill ID: quote'):
            Host(sandbox_directory=None)
