'''用临时工作区真实核对 Windows 授权、条件写入、提交故障与单文件并发。'''
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agent_org.sandbox.files import FileBackend, FileLockRegistry, FileObservationStore, SandboxFileError


class FileStateTests(unittest.TestCase):
    '''可跨平台的锁表与全部会话内存观测验证。示例：unittest discover -s tests。'''

    def test_observation_lru_and_session_isolation(self) -> None:
        '''确认缺失、容量淘汰、失效与其它会话互不影响。'''
        observations = FileObservationStore(2)
        observations.record('报价', 'a', None)
        observations.record('报价', 'b', 'v1')
        observations.record('纪要', 'a', 'v2')
        self.assertIsNone(observations.get('报价', 'a'))
        self.assertTrue(observations.observed('报价', 'a'))
        observations.record('报价', 'c', 'v3')
        self.assertFalse(observations.observed('报价', 'b'))
        observations.invalidate('报价', 'a')
        observations.clear_session('报价')
        self.assertEqual('v2', observations.get('纪要', 'a'))

    def test_lock_cancellation_and_reclamation(self) -> None:
        '''排队取消、持锁异常及独立目标执行后，锁表回到空表。'''
        locks = FileLockRegistry()
        cancel = threading.Event()
        started = threading.Event()
        errors: list[str] = []

        def waiting() -> None:
            '''模拟另一个 Worker 在同一目标排队。'''
            started.set()
            try:
                with locks.hold('a', cancel):
                    self.fail('已取消的请求获取了文件锁')
            except SandboxFileError as error:
                errors.append(error.code)

        with locks.hold('a'):
            thread = threading.Thread(target=waiting)
            thread.start()
            self.assertTrue(started.wait(2))
            with locks.hold('b'):
                self.assertEqual(2, len(locks))
            cancel.set()
            thread.join(2)
            self.assertEqual(['CANCELLED'], errors)
            with self.assertRaisesRegex(SandboxFileError, '到期'), locks.hold('a', timeout=0):
                pass
        with self.assertRaises(ValueError), locks.hold('a'):
            raise ValueError('模拟提交前失败')
        self.assertEqual(0, len(locks))


@unittest.skipUnless(os.name == 'nt', '需要 Windows 本地 NTFS')
class WindowsFileTests(unittest.TestCase):
    '''仅操作本用例新建的目录及文件，安全描述符、令牌与事务均使用真实 API。'''

    def setUp(self) -> None:
        '''准备独立状态库与含中文、空格的临时工作区。'''
        import win32api
        import win32con
        import win32security as sec
        from agent_org.sandbox.windows_security import WorkspaceSecurity
        self.temp: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base: Path = Path(self.temp.name)
        self.root: Path = self.base / '受管 工作区'
        self.root.mkdir()
        # 与设计的两目录实验相同，宿主用户显式拥有目录，所有新增授权仅落在该目录。
        with closing(sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)) as token:
            user = sec.ConvertSidToStringSid(sec.GetTokenInformation(token, sec.TokenUser)[0])
        original = sec.ConvertStringSecurityDescriptorToSecurityDescriptor(
            f'D:P(A;OICI;FA;;;{user})(A;OICI;FA;;;SY)', 1,
        )
        sec.SetNamedSecurityInfo(str(self.root), sec.SE_FILE_OBJECT,
                                 sec.DACL_SECURITY_INFORMATION | sec.PROTECTED_DACL_SECURITY_INFORMATION,
                                 None, None, original.GetSecurityDescriptorDacl(), None)
        self.state: Path = self.base / '私有记录'
        self.security: WorkspaceSecurity = WorkspaceSecurity(self.state)
        self.files: FileBackend = FileBackend(self.state)

    def test_atomic_pages_conflict_and_unknown_commit(self) -> None:
        '''真实 TxF 区分完整/分页、保留 DACL 与 MIC，重复调用与回执不确定均不重放。'''
        from agent_org.sandbox.win_grants import descriptor, walk_objects
        target = self.root / '报价.txt'
        target.write_bytes(b'abcdef')
        before = {p: descriptor(h) for p, h, _ in walk_objects(self.root, writable=False)}
        first = self.security.acquire('a', self.root, 'full-access')
        self.files.probe_write(first)
        second = self.security.acquire('b', self.root, 'full-access')
        read = self.files.read(first, target)
        self.assertEqual(b'cd', self.files.read(first, target, 2, offset=2).data)
        self.assertFalse(self.files.read(first, target, 2).complete)
        self.assertFalse(self.files.observations.observed('a', read.target_key))
        change = self.files.write(first, target, b'xyz', read.version, 'replace')
        self.assertEqual(change, self.files.write(first, target, b'xyz', change.version, 'replace'))
        self.assertEqual({'success': True, 'status': 'written'}, self.files.receipt('a', 'replace'))
        for condition in (None, read.version):
            with self.assertRaises(SandboxFileError) as caught:
                self.files.write(second, target, b'bad', condition, 'race' + str(condition))
            self.assertEqual('STALE_VERSION', caught.exception.code)
        self.assertEqual(b'xyz', target.read_bytes())
        self.assertEqual(before, {p: descriptor(h) for p, h, _ in walk_objects(self.root, writable=False)})
        with patch('agent_org.sandbox.windows_files._commit', return_value=False):
            with self.assertRaises(SandboxFileError) as uncertain:
                self.files.write(first, target, b'unconfirmed', change.version, 'unknown')
        self.assertEqual('WRITE_STATE_UNKNOWN', uncertain.exception.code)
        self.assertFalse(self.files.observations.observed('a', change.target_key))
        reopened = FileBackend(self.state)
        self.assertEqual('WRITE_STATE_UNKNOWN', reopened.receipt('a', 'unknown')['error']['code'])
        with self.assertRaises(SandboxFileError) as replay:
            reopened.write(first, target, b'unconfirmed', change.version, 'unknown')
        self.assertEqual('WRITE_STATE_UNKNOWN', replay.exception.code)
        self.assertEqual(b'xyz', target.read_bytes())
        self.security.release('a')
        self.security.release('b')
        self.files.clear_session('a')
        self.assertIsNone(self.files.receipt('a', 'replace'))
        self.assertIsNotNone(self.files.receipt('a', 'unknown'))

    def test_hardlinks_and_device_names(self) -> None:
        '''宿主完全访问仍不能通过硬链接或设备名提交文件。'''
        outside = self.base / '保持.txt'
        outside.write_bytes(b'original')
        linked = self.root / 'linked.txt'
        os.link(outside, linked)
        context = self.security.acquire('full', self.root, 'full-access')
        old = self.files.read(context, linked)
        for candidate, code in ((linked, 'UNSUPPORTED_LINK_TARGET'),
                                ('file.txt:stream', 'UNSUPPORTED_PATH'), ('nul.txt', 'UNSUPPORTED_PATH')):
            with self.assertRaises(SandboxFileError) as error:
                self.files.write(context, candidate, b'bad', old.version, str(candidate))
            self.assertEqual(code, error.exception.code)
        self.assertEqual(b'original', outside.read_bytes())
        self.security.release('full')

    def test_low_token_shared_grant_and_cleanup(self) -> None:
        '''检验已存在的文件与新文件、共享者关闭顺序、只读令牌以及跨边界写入。'''
        import win32security as sec
        from agent_org.sandbox.win_grants import descriptor, walk_objects
        from agent_org.sandbox.windows_security import impersonate
        folder = self.root / 'nested'
        folder.mkdir()
        existing = folder / 'input.txt'
        existing.write_bytes(b'v1')
        before = {p: descriptor(h) for p, h, _ in walk_objects(self.root, writable=False)}
        writer = self.security.acquire('writer', self.root, 'workspace-write')
        self.files.probe_write(writer)
        self.assertEqual('S-1-16-4096', sec.ConvertSidToStringSid(
            sec.GetTokenInformation(writer.token, sec.TokenIntegrityLevel)[0]
        ))
        self.assertTrue(sec.IsTokenRestricted(writer.token))
        reader = self.security.acquire('reader', self.root, 'read-only')
        self.assertEqual(b'v1', self.files.read(reader, existing).data)
        with impersonate(reader), self.assertRaises(PermissionError):
            existing.write_bytes(b'wrong')
        with impersonate(reader), self.assertRaises(PermissionError):
            existing.unlink()
        change = self.files.write(writer, existing, b'v2', self.files.read(writer, existing).version, 'ok')
        self.assertEqual(change.version, self.files.read(writer, existing).version)
        self.files.write(writer, folder / '新建.txt', b'new', None, 'new')
        with self.assertRaises(SandboxFileError) as denied:
            self.files.write(writer, self.base / 'outside', b'bad', None, 'outside')
        self.assertEqual('TARGET_OUTSIDE_WORKSPACE', denied.exception.code)
        self.security.release('writer')
        self.security.release('writer')
        self.security.check(reader)
        self.security.release('reader')
        after = {p: descriptor(h) for p, h, _ in walk_objects(self.root, writable=False)}
        for item in before:
            self.assertEqual(before[item], after[item])

    def test_partial_initialization_compensated_by_identity(self) -> None:
        '''模拟第一项权限已落盘、下一项失败，恢复原描述符并允许其他工作区继续。'''
        from agent_org.sandbox import win_grants
        target = self.root / 'existing.txt'
        target.write_bytes(b'old')
        before = {p: win_grants.descriptor(h)
                  for p, h, _ in win_grants.walk_objects(self.root, writable=False)}
        original_set = win_grants.set_descriptor
        calls = 0

        def injected(handle: object, value: str) -> None:
            '''仅在测试的第二次设置时制造中断，后续补偿调用真实 API。'''
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError('隔离故障注入')
            original_set(handle, value)

        with patch.object(win_grants, 'set_descriptor', injected), self.assertRaises(SandboxFileError):
            self.security.acquire('fault', self.root, 'workspace-write')
        self.security.recover()
        after = {p: win_grants.descriptor(h)
                 for p, h, _ in win_grants.walk_objects(self.root, writable=False)}
        self.assertEqual(before, after)
        self.assertGreaterEqual(calls, 3)

    def test_conditional_write_excludes_name_and_link_races(self) -> None:
        '''事务写者持锁时，外部改名与添加硬链接均不得改变可见提交目标。'''
        from agent_org.sandbox import windows_files
        target = self.root / 'file'
        target.write_bytes(b'old')
        ctx = self.security.acquire('a', self.root, 'full-access')
        old = self.files.read(ctx, target)
        original_write = windows_files.win32file.WriteFile

        def write_while_observed(handle: object, data: bytes) -> tuple[int, int]:
            '''模拟事务锁定真实对象后，另一个进程并行尝试换名、链接和读取。'''
            import win32con
            from agent_org.sandbox.win_handles import SHARE_ALL, named_handle
            with closing(named_handle(target, win32con.GENERIC_READ, SHARE_ALL)) as observer:
                self.assertEqual(b'old', windows_files.win32file.ReadFile(observer, 3)[1])
            with self.assertRaises(OSError):
                target.rename(self.root / 'replaced')
            with self.assertRaises(OSError):
                os.link(target, self.base / 'outside')
            return original_write(handle, data)

        with patch.object(windows_files.win32file, 'WriteFile', write_while_observed):
            self.files.write(ctx, target, b'new', old.version, 'update')
        self.assertEqual(b'new', target.read_bytes())
        self.assertFalse((self.base / 'outside').exists())
        self.security.release('a')

    def test_changed_parent_and_junction_are_rejected(self) -> None:
        '''审批后的同名父目录替换和联接均不能改变实际发布位置。'''
        import _winapi
        folder = self.root / 'inside'
        folder.mkdir()
        ctx = self.security.acquire('full', self.root, 'full-access')
        approved = self.files.target_key(ctx, folder / 'new')
        folder.rename(self.root / 'former')
        folder.mkdir()
        with self.assertRaises(SandboxFileError) as changed:
            self.files.write(ctx, folder / 'new', b'bad', None, 'old', expected_target_key=approved)
        self.assertEqual('TARGET_CHANGED', changed.exception.code)
        outside = self.base / 'outside'
        outside.mkdir()
        junction = self.root / 'junction'
        _winapi.CreateJunction(str(outside), str(junction))
        with self.assertRaises(SandboxFileError) as link:
            self.files.write(ctx, junction / 'new', b'bad', None, 'link')
        self.assertEqual('UNSUPPORTED_LINK_TARGET', link.exception.code)
        self.assertFalse((outside / 'new').exists())
        junction.rmdir()
        self.security.release('full')

    def test_protected_file_keeps_dacl_and_medium_integrity(self) -> None:
        '''工作区内部单独保护的文件仍拒绝 Low 写者，显式完全访问能原子更新内容。'''
        import win32con
        import win32security as sec
        from agent_org.sandbox.win_grants import descriptor, set_descriptor
        from agent_org.sandbox.win_handles import READ_ATTRIBUTES, named_handle
        target = self.root / 'protected'
        target.write_bytes(b'secret')
        with closing(named_handle(target, READ_ATTRIBUTES | win32con.READ_CONTROL
                                  | win32con.WRITE_DAC | win32con.WRITE_OWNER)) as handle:
            owner = sec.GetSecurityInfo(handle, sec.SE_FILE_OBJECT, sec.OWNER_SECURITY_INFORMATION)
            sid = sec.ConvertSidToStringSid(owner.GetSecurityDescriptorOwner())
            set_descriptor(handle, f'D:P(A;;FA;;;{sid})S:(ML;;NW;;;ME)')
            original = descriptor(handle)
        writer = self.security.acquire('w', self.root, 'workspace-write')
        before = self.files.read(writer, target)
        with self.assertRaises(SandboxFileError) as denied:
            self.files.write(writer, target, b'bad', before.version, 'try')
        self.assertEqual('PERMISSION_DENIED', denied.exception.code)
        self.assertEqual(b'secret', target.read_bytes())
        full = self.security.acquire('full', self.root, 'full-access')
        self.files.write(full, target, b'updated', self.files.read(full, target).version, 'replace')
        with closing(named_handle(target, READ_ATTRIBUTES | win32con.READ_CONTROL)) as handle:
            self.assertEqual(original, descriptor(handle))
        self.security.release('full')
        self.security.release('w')

    def test_shared_writer_restart_and_cross_workspace_deletion(self) -> None:
        '''重开宿主恢复原引用、复核工作区 SID 隔离和两方都有的目标自身删除权限。'''
        from agent_org.sandbox.windows_security import WorkspaceSecurity, impersonate
        left, right = self.root / '甲', self.root / '乙'
        left.mkdir()
        right.mkdir()
        for folder in (left, right):
            (folder / 'original').write_bytes(b'keep')
        self.security.acquire('one', left, 'workspace-write')
        reopened = WorkspaceSecurity(self.state)
        reopened.recover()
        first = reopened.acquire('one', left, 'workspace-write')
        second = reopened.acquire('two', right, 'workspace-write')
        for ctx, own, other in ((first, left, right), (second, right, left)):
            with impersonate(ctx):
                made = own / 'own'
                made.write_bytes(b'own')
                made.rename(own / 'renamed')
                (own / 'renamed').unlink()
                with self.assertRaises(PermissionError):
                    (other / 'original').unlink()
        self.assertEqual(b'keep', (left / 'original').read_bytes())
        self.assertEqual(b'keep', (right / 'original').read_bytes())
        with impersonate(first):
            (left / 'original').unlink()
        reopened.release('one')
        reopened.release('two')
        self.security.release('one')

    def test_restarted_partial_grant_only_restores_its_own_changes(self) -> None:
        '''重演授权落盘、尚未发布会话时宿主退出；外部改变过的对象留待人工核实。'''
        from agent_org.sandbox import win_grants
        from agent_org.sandbox.storage import connect
        from agent_org.sandbox.windows_security import WorkspaceSecurity
        baseline = {p: win_grants.descriptor(h)
                    for p, h, _ in win_grants.walk_objects(self.root, writable=False)}
        with patch.object(self.security, '_verify', side_effect=InterruptedError()), \
                patch.object(self.security, '_restore', side_effect=InterruptedError()), \
                self.assertRaises(SandboxFileError):
            self.security.acquire('partial', self.root, 'workspace-write')
        reopened = WorkspaceSecurity(self.state)
        reopened.recover()
        reopened.recover()
        self.assertEqual(baseline, {p: win_grants.descriptor(h)
                                    for p, h, _ in win_grants.walk_objects(self.root, writable=False)})
        with closing(connect(self.state)) as db:
            self.assertEqual(0, db.execute('SELECT count(*) FROM workspace_refs').fetchone()[0])
            self.assertEqual(0, db.execute('SELECT count(*) FROM workspace_grants').fetchone()[0])

    def test_external_acl_change_is_quarantined(self) -> None:
        '''关闭前第三方改变 ACL 时保留该变化，不用过期基线回滚。'''
        from agent_org.sandbox import win_grants
        from agent_org.sandbox.windows_security import WorkspaceSecurity
        self.security.acquire('existing', self.root, 'workspace-write')
        for _, handle, _ in win_grants.walk_objects(self.root, writable=True):
            current = win_grants.descriptor(handle)
            prefix, rules, label = win_grants._parts(current)
            custom = prefix + ''.join(rules) + '(A;;FR;;;BG)' + label
            win_grants.set_descriptor(handle, custom)
            expected = win_grants.descriptor(handle)
        with self.assertRaises(SandboxFileError) as error:
            self.security.release('existing')
        self.assertEqual('CLEANUP_PENDING', error.exception.code)
        reopened = WorkspaceSecurity(self.state)
        reopened.recover()
        with self.assertRaises(SandboxFileError) as denied:
            reopened.acquire('new', self.root, 'workspace-write')
        self.assertEqual('CLEANUP_PENDING', denied.exception.code)
        actual = [win_grants.descriptor(h) for _, h, _ in
                  win_grants.walk_objects(self.root, writable=False)]
        self.assertEqual([expected], actual)
