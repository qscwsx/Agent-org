'''在宿主真实管理入口验证权限模式、版本、审批、暂停重绑、恢复及参数配置。'''
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import patch

from agent_org.host import Host
from agent_org.harness import configuration as cfg
from agent_org.harness.context.messages import ToolCall
from agent_org.harness.capabilities.tools.presentation import PurposeExtension
from agent_org.sandbox import Operation, PermissionProfile, SandboxError, SandboxManager, SessionBinding
from agent_org.sandbox.contracts import ApprovalDecision
from agent_org.sandbox.storage import connect


class Approval:
    '''隔离事项的模拟宿主。示例：gate.release.set() 只放行当前报价请求。'''

    def __init__(self) -> None:
        '''用独立事件控制报价的审批返回时刻。'''
        self.entered: Event = Event()
        self.release: Event = Event()
        self.requests: list[Operation] = []

    def decide(self, request: Operation, cancel: Event) -> ApprovalDecision:
        '''只处理报价事项，模拟用户答复与暂停同时发生时返回迟到的同意。'''
        self.requests.append(request)
        self.entered.set()
        if request.task_id != '报价':
            return 'reject'
        return 'approve_once' if self.release.wait(10) else 'cancelled'


@skipUnless(os.name == 'nt', '管理器实机验收需要 Windows')
class ManagerTests(TestCase):
    '''每项验证新建 Windows 目录、状态库及独立 Agent。例如运行 unittest discover。'''

    def setUp(self) -> None:
        '''仅在临时目录的工作区赋予宿主 SID，明确隔离于项目、凭证和真实会话。'''
        import win32api
        import win32con
        import win32security as security
        self.temp: TemporaryDirectory[str] = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root: Path = base / '授权 工作区'
        self.root.mkdir()
        with closing(security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)) as t:
            user = security.ConvertSidToStringSid(security.GetTokenInformation(t, security.TokenUser)[0])
        acl = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            f'D:P(A;OICI;FA;;;{user})(A;OICI;FA;;;SY)', 1,
        ).GetSecurityDescriptorDacl()
        security.SetNamedSecurityInfo(str(self.root), security.SE_FILE_OBJECT,
                                      security.DACL_SECURITY_INFORMATION |
                                      security.PROTECTED_DACL_SECURITY_INFORMATION,
                                      None, None, acl, None)
        self.private: Path = base / '宿主'
        self.gate: Approval = Approval()
        self.manager: SandboxManager = SandboxManager(self.private, approval=self.gate)
        self.addCleanup(self.manager.close)
        self.binding: SessionBinding = SessionBinding(
            '项目', '报价', '报价员', self.root, PermissionProfile.WORKSPACE_WRITE,
            operations={'fs.read': 'allow', 'fs.write': 'allow'},
        )

    def test_direct_tool_session(self) -> None:
        """由独立工具直接请求真实沙箱，缺少凭证时不能隐式使用已知会话。"""
        from agent_org.harness.capabilities.tools.adapter import ToolAdapter
        from agent_org.harness.capabilities.tools.builtin import sandbox_definitions
        from agent_org.harness.sandbox_tools import sandbox_binding

        session = self.manager.open_session(self.binding)
        tools = ToolAdapter(sandbox_definitions())
        snap = tools.snapshot(['write_file', 'read_file'])
        write = ToolCall('存', 'write_file', {'path': '独立.txt', 'content': '甲'})
        read = ToolCall('读', 'read_file', {'path': '独立.txt'})
        with sandbox_binding(session, snap.specs) as binding:
            denied, = tools.execute_tool_calls([write], binding=binding, snapshot=snap)
            self.assertEqual(denied.content['error']['code'], 'PERMISSION_DENIED')
            self.assertFalse((self.root / '独立.txt').exists())
            saved, opened = tools.execute_tool_calls(
                [write, read], binding=binding, snapshot=snap,
                auth={'存': session.session_id, '读': session.session_id},
            )
            self.assertEqual(saved.content['status'], 'written')
            self.assertEqual(opened.content['content'], '甲')
        self.assertFalse(session.closed)
        self.assertEqual(session.receipt('存')['status'], 'written')

    def test_decorated_file_operations(self) -> None:
        """实机核对改名后的读取送达、动态写入路径及同批版本竞争。"""
        from test_tool_decorator import read_document, save_document

        session = self.manager.open_session(self.binding)
        target = self.root / '报价.txt'
        target.write_text('原始值', encoding='utf-8')
        with Host(sandbox_directory=None) as host:
            state = host.open_worker(self.binding.agent_id)
            bound = state.attach_sandbox(self.manager, auth=session.session_id)
            state.register_tools([read_document, save_document])
            calls = [
                ToolCall('读', 'read_document', {'path': target.name}),
                ToolCall('写甲', 'save_document', {'name': '报价', 'content': '甲'}),
                ToolCall('写乙', 'save_document', {'name': '报价', 'content': '乙'}),
            ]
            read, = host.tools.execute_tool_calls([calls[0]], state=state, auth=session.session_id)
            self.assertEqual(read.content['content'], '原始值')
            bound.confirm_result('读', read.content)
            first, second = host.tools.execute_tool_calls(
                calls[1:], state=state, auth={c.id: session.session_id for c in calls[1:]},
            )
            self.assertEqual(first.content['status'], 'written')
            self.assertEqual(second.content['error']['code'], 'STALE_VERSION')
            self.assertEqual(target.read_text(encoding='utf-8'), '甲')

    def test_host_owned_binding_and_stale_snapshot(self) -> None:
        '''从宿主挂载真实适配器。例如升级到可写后，旧快照、旧凭证均不能创建文件。'''
        reader = self.manager.open_session(replace(self.binding, profile_id=PermissionProfile.READ_ONLY))
        other = self.manager.open_session(replace(self.binding, agent_id='纪要员'))
        host = Host(sandbox_directory=None)
        adapter = host.tools
        self.addCleanup(host.close)
        state = host.open_worker(reader.binding.agent_id)
        state.attach_sandbox(self.manager, auth=reader.session_id)
        snapshot = adapter.snapshot(state=state)
        args = {'path': '决定.txt', 'content': '统一含税'}
        denied, = adapter.execute_tool_calls(
            [ToolCall('原请求', 'write_file', args)], state=state,
            snapshot=snapshot, auth=reader.session_id,
        )
        self.assertEqual(denied.content['error']['code'], 'PERMISSION_DENIED')
        self.assertIn('只读', state.environment_for(snapshot))
        self.assertNotIn(reader.session_id, snapshot.instructions())
        for auth in (None, '', '不存在', other.session_id):
            result = reader.execute('read_file', {'path': '决定.txt'}, '读', auth=auth)
            self.assertEqual(result['error']['code'], 'PERMISSION_DENIED')
        self.assertEqual(reader.execute('list_jobs', {}, '缺凭证')['error']['code'], 'PERMISSION_DENIED')
        reader.pause()
        writer = self.manager.rebind_session(reader.session_id, self.binding, request_id='切换可写')
        state.attach_sandbox(self.manager, auth=writer.session_id)
        writer.resume()
        stale, = adapter.execute_tool_calls([ToolCall('旧快照', 'write_file', args)], state=state, snapshot=snapshot)
        self.assertFalse(stale.content['success'])
        image, = adapter.execute_tool_calls(
            [ToolCall('旧图片', 'view_image', {'path': '报价.png'})], state=state, snapshot=snapshot,
        )
        self.assertEqual(image.content['error']['code'], 'TOOL_REVOKED')
        self.assertEqual(
            writer.execute('write_file', args, '晚到', auth=reader.session_id)['error']['code'],
            'PERMISSION_DENIED',
        )
        self.assertFalse((self.root / '决定.txt').exists())
        written, = adapter.execute_tool_calls(
            [ToolCall('新请求', 'write_file', args)], state=state, auth=writer.session_id,
        )
        self.assertEqual(written.content['status'], 'written')
        self.assertEqual((self.root / '决定.txt').read_text(encoding='utf-8'), '统一含税')
        host.close()
        self.assertIs(self.manager.session(writer.session_id), writer)
        self.assertEqual(self.manager.close_session(writer.session_id), 'closed')

    def test_unmount_while_approval_is_pending(self) -> None:
        '''卸载时已有请求仍由原接入层结算。例如原审批完成后才能接管同一绑定。'''
        session = self.manager.open_session(replace(self.binding, operations={'fs.read': 'ask'}))
        first = Host(sandbox_directory=None)
        second = Host(sandbox_directory=None)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        first_state = first.open_worker(session.binding.agent_id)
        second_state = second.open_worker(session.binding.agent_id)
        first_state.attach_sandbox(self.manager, auth=session.session_id)
        closing = Event()
        first_state.add_cleanup(lambda: None, interrupt=closing.set)
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(
                first.tools.execute_tool_calls, [ToolCall('读取', 'read_file', {'path': '草稿'})],
                state=first_state, auth=session.session_id,
            )
            self.assertTrue(self.gate.entered.wait(5))
            try:
                drained = pool.submit(first.close_worker, first_state)
                self.assertTrue(closing.wait(5))
                self.assertFalse(drained.done())
                with self.assertRaisesRegex(ValueError, 'ALREADY_BOUND'):
                    second_state.attach_sandbox(self.manager, auth=session.session_id)
            finally:
                self.gate.release.set()
            result, = pending.result(timeout=5)
            drained.result(timeout=5)
        self.assertTrue(result.content['success'])
        second_state.attach_sandbox(self.manager, auth=session.session_id)
        self.assertIn('read_file', second.tools.snapshot(state=second_state).schemas())

    def test_approval_distinguishes_read_and_cancel(self) -> None:
        '''同目标同用途时按具体动作审批。例如允许读取输出、拒绝终止，后台作业继续。'''
        session = self.manager.open_session(replace(
            self.binding, profile_id=PermissionProfile.FULL_ACCESS, powershell='5.1',
            operations={'command.run': 'allow', 'command.control': 'ask'},
        ))
        host = Host(sandbox_directory=None)
        adapter = host.tools
        self.addCleanup(host.close)
        state = host.open_worker(session.binding.agent_id)
        state.attach_sandbox(self.manager, auth=session.session_id)
        start, = adapter.execute_tool_calls([ToolCall('启动', 'powershell', {
            'command': 'Start-Sleep -Seconds 15', 'timeout_ms': 20000, 'yield_time_ms': 0,
        })], state=state, auth=session.session_id)
        args = {'job_id': start.content['job_id'], 'purpose': '核对当前进度'}
        state.extensions.add(PurposeExtension())

        def decide(request: Operation, cancel: Event) -> ApprovalDecision:
            '''按动作选择，例如 read_job_output 只放行一次。'''
            self.gate.requests.append(request)
            return 'approve_once' if request.action == 'read_job_output' else 'reject'

        with patch.object(self.gate, 'decide', side_effect=decide):
            page, denied = adapter.execute_tool_calls([
                ToolCall('读输出', 'read_job_output', args), ToolCall('终止', 'cancel_job', args),
            ], state=state, auth={'读输出': session.session_id, '终止': session.session_id})
        self.assertEqual(page.content['status'], 'running')
        self.assertEqual(denied.content['error']['code'], 'APPROVAL_REJECTED')
        read, cancel = self.gate.requests
        self.assertEqual((read.action, cancel.action), ('read_job_output', 'cancel_job'))
        self.assertEqual((read.target, read.operation, read.purpose),
                         (cancel.target, 'command.control', cancel.purpose))
        self.assertEqual(cancel.operation, 'command.control')
        self.assertEqual(session.get_status(read.target)['status'], 'running')

    def test_management_and_observed_write(self) -> None:
        '''通过五个管理入口验证描述、目录、真实写入、有限页、冲突和重复关闭。'''
        self.assertTrue(self.manager.list_backends()[0]['available'])
        self.assertEqual({p.value for p in PermissionProfile},
                         {p['profile_id'] for p in self.manager.list_profiles('windows-native')})
        target = self.root / '报价.txt'
        target.write_text('甲乙', encoding='utf-8')
        writer = self.manager.open_session(self.binding, request_id='派工')
        self.assertIs(writer, self.manager.open_session(self.binding, request_id='派工'))
        reader = self.manager.open_session(replace(
            self.binding, agent_id='复核员', profile_id=PermissionProfile.READ_ONLY,
        ))
        self.assertEqual('deny', reader.describe()['operations']['fs.write'])
        args = {'path': target.name, 'content': '统一含税'}
        denied = reader.invoke('write_file', args, '1')
        self.assertEqual('PERMISSION_DENIED', denied['error']['code'])
        with patch.object(cfg, 'FILE_READ_PAGE_BYTES', 4):
            first = writer.invoke('read_file', {'path': target.name}, '页1')
            self.assertEqual(('甲', 3, False), (first['content'], first['next_offset'], first['complete']))
            second = writer.invoke('read_file', {'path': target.name, 'offset': 3}, '页2')
            self.assertEqual(('乙', None, False), (second['content'], second['next_offset'], second['complete']))
        writer.confirm_read('页1')
        full = writer.invoke('read_file', {'path': target.name}, '全文')
        self.assertTrue(full['complete'])
        self.assertFalse(writer.invoke('write_file', args, '未送达')['success'])
        writer.confirm_read('全文')
        self.assertEqual('written', writer.invoke('write_file', args, '已确认')['status'])
        self.assertTrue(writer.invoke('write_file', args, '已确认')['success'])
        self.assertEqual('REQUEST_CONFLICT', writer.invoke(
            'write_file', {**args, 'content': '另一项修改'}, '已确认')['error']['code'])
        self.assertEqual('统一含税', target.read_text(encoding='utf-8'))
        for _ in range(2):
            self.assertEqual('closed', reader.close())
        self.assertTrue(writer.invoke('write_file', {'path': '第二份.txt', 'content': '2'}, '2')['success'])

    def test_approval_pause_and_independent_minutes(self) -> None:
        '''报价等待时纪要可以工作；暂停中的迟到审批不会启动旧操作或放行另一事项。'''
        quotes = self.manager.open_session(replace(self.binding, operations={'fs.write': 'ask'}))
        minutes = self.manager.open_session(replace(self.binding, task_id='会议纪要', agent_id='纪要员'))
        args = {'path': '报价.txt', 'content': '含税'}
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(quotes.invoke, 'write_file', args, '口径确认')
            self.assertTrue(self.gate.entered.wait(5))
            self.assertTrue(minutes.invoke('write_file', {'path': '纪要.txt', 'content': '草稿'}, '起草')['success'])
            self.assertEqual([str(self.root / '报价.txt').lower()], list(self.gate.requests[0].write_set))
            self.assertEqual('not_started', quotes.receipt('口径确认')['status'])
            with self.assertRaises(SandboxError):
                self.manager.rebind_session(quotes.session_id, self.binding, request_id='未经暂停')
            with patch.object(cfg, 'SESSION_DRAIN_TIMEOUT_SECONDS', 0.01):
                self.assertEqual('pausing', quotes.pause())
            with self.assertRaises(SandboxError):
                self.manager.rebind_session(quotes.session_id, self.binding, request_id='尚未收尾')
            self.gate.release.set()
            self.assertFalse(pending.result(timeout=5)['success'])
        self.assertFalse((self.root / '报价.txt').exists())
        self.assertEqual('paused', quotes.pause())
        changed = self.manager.rebind_session(quotes.session_id, self.binding, request_id='用户改权')
        self.assertIs(changed, self.manager.rebind_session(
            quotes.session_id, self.binding, request_id='用户改权',
        ))
        self.assertTrue(quotes.closed)
        self.assertTrue(changed.paused)
        self.assertGreater(changed.generation, quotes.generation)
        self.assertEqual('SESSION_INACTIVE', changed.invoke('write_file', args, '暂停')['error']['code'])
        changed.resume()
        self.assertTrue(changed.invoke('write_file', args, '新确认')['success'])

    def test_missing_executor_and_read_only_snapshot(self) -> None:
        '''核对执行器缺失与只读绑定。例如只读 Worker 可读取文件。'''
        self.manager._shell_paths['7'] = self.root / '不存在.exe'
        with self.assertRaisesRegex(SandboxError, 'pwsh.exe'):
            self.manager.open_session(replace(self.binding, operations={'command.run': 'allow'}))
        session = self.manager.open_session(replace(self.binding, profile_id=PermissionProfile.READ_ONLY))
        host = Host(sandbox_directory=None)
        adapter = host.tools
        self.addCleanup(host.close)
        state = host.open_worker(session.binding.agent_id)
        state.attach_sandbox(self.manager, auth=session.session_id)
        self.assertIn('read_file', adapter.snapshot(state=state).schemas())
        self.assertIn('write_file', adapter.snapshot(state=state).schemas())
        self.assertIn('powershell', adapter.snapshot(state=state).schemas())

    def test_restart_at_rebind_and_one_time_call(self) -> None:
        '''让独立宿主在记录重绑意图后退出，核实授权、代次、暂停状态及原文件回执。'''
        store = self.private.parent / '重启库'
        code = """
import os, sys
from pathlib import Path
from dataclasses import replace
from agent_org.sandbox import SandboxManager, SessionBinding, PermissionProfile
m = SandboxManager(Path(sys.argv[1]))
b = SessionBinding('项目','报价','报价员',Path(sys.argv[2]),PermissionProfile.WORKSPACE_WRITE,
                   operations={'fs.read':'allow','fs.write':'allow'})
s = m.open_session(b, request_id='旧派工')
assert s.invoke('write_file',{'path':'决定.txt','content':'统一含税'},'决定')['success']
assert s.pause() == 'paused'
m.journal.plan(replace(b,profile_id=PermissionProfile.READ_ONLY),'重绑意图',s.session_id)
os._exit(0)
"""
        env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
        subprocess.run([sys.executable, '-s', '-c', code, str(store), str(self.root)],
                       env=env, check=True, timeout=30)
        with SandboxManager(store) as recovered:
            old, new = recovered.journal.bindings()
            self.assertEqual(('closed', 'paused'), (old['state'], new['state']))
            self.assertEqual('written', recovered.journal.receipt(old['id'], '决定')['status'])
            current = recovered.session(new['id'])
            current.resume()
            self.assertEqual('统一含税', current.invoke('read_file', {'path': '决定.txt'}, '读')['content'])
            self.assertEqual('deny', current.describe()['operations']['fs.write'])
        with closing(connect(store)) as db:
            self.assertEqual(1, db.execute('PRAGMA user_version').fetchone()[0])
            self.assertEqual('ok', db.execute('PRAGMA integrity_check').fetchone()[0])

    def test_host_retries_pending_session(self) -> None:
        '''首次关闭等待沙箱回执。重试时应使用同一绑定，确认关闭后才释放报价身份。'''
        self.manager.close()
        with Host(sandbox_directory=self.private) as host:
            state = host.open_worker(self.binding.agent_id, binding=self.binding)
            session = state.sandbox_tools.session
            with patch.object(host.sandbox, 'close_session', return_value='cleanup_pending'):
                with self.assertRaises(SandboxError) as pending:
                    host.close_worker(state)
                self.assertEqual(pending.exception.code, 'CLEANUP_PENDING')
                with self.assertRaisesRegex(ValueError, 'WORKER_SCOPE_UNAVAILABLE'):
                    host.open_worker(state.worker_id)
            host.close_worker(state)
            self.assertTrue(session.closed)
            self.assertIsNot(host.open_worker(state.worker_id), state)

    def test_quotes_and_minutes_restart(self) -> None:
        '''报价等口径期间交付纪要草稿。正常重启后找回报价决定，模拟纪要发送仍需单独授权。'''
        # 此场景由应用宿主管理整个沙箱生命周期，先释放夹具的独立管理器。
        self.manager.close()
        host = Host(sandbox_directory=self.private, approval=self.gate)
        self.addCleanup(host.close)
        quote_state = host.open_worker(
            self.binding.agent_id,
            binding=replace(self.binding, operations={'fs.write': 'ask'}),
        )
        note_state = host.open_worker(
            '纪要员',
            binding=replace(
                self.binding,
                task_id='会议纪要',
                agent_id='纪要员',
                operations={'fs.write': 'allow'},
            ),
        )
        quotes = quote_state.sandbox_tools.session
        notes = note_state.sandbox_tools.session
        tax = {'path': '选定口径.txt', 'content': '统一含税'}
        with ThreadPoolExecutor() as pool:
            decision = pool.submit(
                host.tools.execute_tool_calls,
                [ToolCall('接受采购口径', 'write_file', tax)],
                state=quote_state, auth=quotes.session_id,
            )
            self.assertTrue(self.gate.entered.wait(5))
            result, = host.tools.execute_tool_calls([ToolCall(
                '完成草稿', 'write_file', {'path': '纪要草稿.txt', 'content': '待审核'},
            )], state=note_state, auth=notes.session_id)
            self.assertTrue(result.content['success'])
            self.gate.release.set()
            self.assertTrue(decision.result(timeout=5)[0].content['success'])
        notes.pause()
        delivery = host.sandbox.rebind_session(
            notes.session_id, replace(notes.binding, operations={'fs.write': 'ask'}), request_id='发送审批',
        )
        host.close()
        with Host(sandbox_directory=self.private, approval=self.gate) as recovered:
            restarted = recovered.sandbox
            restored_quote = recovered.open_worker(quotes.binding.agent_id)
            restored_note = recovered.open_worker(notes.binding.agent_id)
            restored_quote.attach_sandbox(restarted, auth=quotes.session_id)
            restored_note.attach_sandbox(restarted, auth=delivery.session_id)
            quote = restarted.session(quotes.session_id)
            self.assertTrue(quote.paused)
            quote.resume()
            confirmed, = recovered.tools.execute_tool_calls(
                [ToolCall('接受采购口径', 'write_file', tax)], state=restored_quote,
                auth=quote.session_id,
            )
            self.assertTrue(confirmed.content['success'])
            self.assertEqual(1, len(self.gate.requests))
            self.assertEqual('统一含税', (self.root / '选定口径.txt').read_text(encoding='utf-8'))
            note = restarted.session(delivery.session_id)
            self.assertTrue(note.paused)
            note.resume()
            denied, = recovered.tools.execute_tool_calls([ToolCall(
                '模拟发送', 'write_file', {'path': '模拟已发送.txt', 'content': '发送'},
            )], state=restored_note, auth=note.session_id)
            self.assertEqual('APPROVAL_REJECTED', denied.content['error']['code'])
            recovered.close_worker(restored_quote)
            self.assertTrue(quote.closed)
            self.assertFalse(note.closed)
            recovered.close_worker(restored_note)
            self.assertFalse((self.root / '模拟已发送.txt').exists())

    def test_unknown_cleanup_blocks_new_binding(self) -> None:
        '''注入旧组退出待确认的边界。新代次不得发布，重复同一重绑可在核实后继续。'''
        previous = self.manager.open_session(self.binding)
        previous.pause()
        reduced = replace(self.binding, profile_id=PermissionProfile.READ_ONLY)
        with patch.object(self.manager.runtime, 'close_session', return_value=False):
            with self.assertRaisesRegex(SandboxError, '旧进程组'):
                self.manager.rebind_session(previous.session_id, reduced, request_id='降级')
            current = self.manager.describe_agent(self.binding.agent_id)
            self.assertEqual('paused', current['state'])
            self.assertIsNone(current['session_id'])
        current = self.manager.rebind_session(previous.session_id, reduced, request_id='降级')
        self.assertTrue(current.paused)
        self.assertEqual(previous.generation + 1, current.generation)

    def test_approval_timeout_and_quarantined_workspace(self) -> None:
        '''改变审批期限并注入共享授权隔离状态。超时或暂停期间的同意都不能落盘。'''
        writer = self.manager.open_session(replace(self.binding, operations={'fs.write': 'ask'}))
        args = {'path': '待决定.txt', 'content': '草稿'}
        with patch.object(cfg, 'APPROVAL_TIMEOUT_SECONDS', 0.05):
            result = writer.invoke('write_file', args, '超时调用')
        self.assertEqual('APPROVAL_TIMEOUT', result['error']['code'])
        self.gate.release.set()
        with writer._cv:
            self.assertTrue(writer._cv.wait_for(lambda: not writer._approvals, 5))
        self.gate.release.clear()
        self.gate.entered.clear()
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(writer.invoke, 'write_file', args, '等待审批')
            self.assertTrue(self.gate.entered.wait(5))
            with self.manager.journal.transaction() as db:
                db.execute("UPDATE workspace_grants SET phase='quarantined'")
            self.assertEqual('unavailable', writer.describe()['operations']['fs.write'])
            self.gate.release.set()
            self.assertFalse(pending.result(timeout=5)['success'])
        self.assertFalse((self.root / '待决定.txt').exists())

    def test_concurrent_approval_consumes_one_start(self) -> None:
        '''相同调用只询问一次审批并启动一次。相同编号改脚本时单独返回冲突。'''
        session = self.manager.open_session(replace(
            self.binding, profile_id=PermissionProfile.FULL_ACCESS, powershell='5.1',
            operations={'command.run': 'ask'},
        ))
        args = {'command': "Add-Content -LiteralPath once.txt -Value collected",
                'timeout_ms': 10000, 'yield_time_ms': 4000}
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(session.invoke, 'powershell', args, '唯一审批')
            self.assertTrue(self.gate.entered.wait(5))
            self.assertEqual('not_started', session.invoke('powershell', args, '唯一审批')['status'])
            conflict = session.invoke('powershell', {**args, 'command': 'Get-Location'}, '唯一审批')
            self.assertEqual('REQUEST_CONFLICT', conflict['error']['code'])
            self.gate.release.set()
            original = pending.result(timeout=8)
        replay = session.invoke('powershell', args, '唯一审批')
        self.assertEqual(original['job_id'], replay['job_id'])
        self.assertEqual('succeeded', replay['status'])
        self.assertEqual(['collected'], (self.root / 'once.txt').read_text().splitlines())
        self.assertEqual(1, len(self.gate.requests))

    def test_storage_failure_before_and_after_action(self) -> None:
        '''分别注入意图与回执保存失败。前者禁止写盘，后者依据文件提交账本补记一次成功。'''
        writer = self.manager.open_session(self.binding)
        args = {'path': '一次写入.txt', 'content': '唯一内容'}
        fault = sqlite3.OperationalError('隔离故障')
        with patch.object(self.manager.journal, 'prepare_call', side_effect=fault):
            result = writer.invoke('write_file', args, '未派发')
        self.assertEqual('not_started', result['status'])
        self.assertFalse((self.root / '一次写入.txt').exists())
        with patch.object(self.manager.journal, 'finish', side_effect=fault):
            result = writer.invoke('write_file', args, '丢失回执')
        self.assertEqual('state_unknown', result['status'])
        self.assertEqual('written', writer.receipt('丢失回执')['status'])
        self.assertTrue(writer.invoke('write_file', args, '丢失回执')['success'])

    def test_failed_rebind_stays_paused(self) -> None:
        '''新执行器失效后只能从暂停重选，新会话不因普通 open_session 自动执行。'''
        writer = self.manager.open_session(self.binding)
        writer.pause()
        self.manager._shell_paths['7'] = self.root / '缺失.exe'
        bad = replace(self.binding, operations={'command.run': 'allow'})
        with self.assertRaisesRegex(SandboxError, 'pwsh'):
            self.manager.rebind_session(writer.session_id, bad, request_id='无执行器')
        with self.assertRaises(SandboxError):
            self.manager.open_session(self.binding)
        changed = self.manager.rebind_session(writer.session_id, self.binding, request_id='重新选择')
        self.assertTrue(changed.paused)

    def test_screenshot_policy(self) -> None:
        '''验证截图读取遵循当前沙箱权限。例如暂停后拒绝读取。'''
        from PIL import Image
        from agent_org.harness.model.image_base64 import read_image
        picture = self.root / '原图.png'
        Image.new('RGB', (2, 2)).save(picture)
        view = self.manager.open_session(replace(self.binding, profile_id=PermissionProfile.FULL_ACCESS))
        self.assertEqual('image/png', read_image(picture, allowed_directory=self.root,
                                               reader=view.read_screenshot)[1])
        with patch.object(cfg, 'SCREENSHOT_MAX_BYTES', 2), self.assertRaises(ValueError):
            read_image(picture, allowed_directory=self.root, reader=view.read_screenshot)
        view.pause()
        with self.assertRaises(PermissionError):
            read_image(picture, allowed_directory=self.root, reader=view.read_screenshot)

    def test_real_shell_and_pause(self) -> None:
        '''两个已安装的 PowerShell 在 Low 令牌下写入，主动暂停后重绑并实测禁止覆盖。'''
        for version, binary in (('7', 'pwsh.exe'), ('5.1', 'powershell.exe')):
            if not shutil.which(binary):
                self.skipTest(f'本机未安装 {binary}')
            with self.subTest(version=version):
                spec = replace(self.binding, agent_id='命令' + version, powershell=version,
                               operations={'fs.read': 'allow', 'fs.write': 'allow', 'command.run': 'allow'})
                writable = self.manager.open_session(spec)
                run = {'command': "Set-Content -LiteralPath '沙箱.txt' -Value '原文'; '已创建'",
                       'yield_time_ms': 5000, 'timeout_ms': 10000}
                result = writable.invoke('powershell', run, '写入')
                self.assertEqual('succeeded', result['status'], result)
                self.assertIn('已创建', result['stdout'])
                self.assertTrue(result['process_group_exited'])
                self.assertEqual('paused', writable.pause())
                reviewed = self.manager.rebind_session(
                    writable.session_id, replace(spec, profile_id=PermissionProfile.READ_ONLY),
                    request_id='降级' + version,
                )
                reviewed.resume()
                protected = self.root / '沙箱.txt'
                original = protected.read_bytes()
                command = ("$ErrorActionPreference='Stop'; try {Set-Content -LiteralPath '沙箱.txt' "
                           "-Value '改变'; 'unexpected'} catch {'refused:' + $_.Exception.HResult}")
                refusal = reviewed.invoke('powershell', {**run, 'command': command}, '只读测试')
                self.assertEqual('succeeded', refusal['status'], refusal)
                self.assertIn('refused:', refusal['stdout'])
                self.assertEqual(original, protected.read_bytes())
                self.assertEqual('closed', reviewed.close())
