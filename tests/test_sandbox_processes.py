'''用可控进程组和隔离 Windows 目录验证作业计时、管道、命令归属和实际组回收。'''

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from typing import BinaryIO
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from agent_org.harness import configuration as cfg
from agent_org.sandbox.processes import ProcessError, ProcessRuntime


class ControlledGroup:
    '''保持两个真实管道，显式触发输出及退出。示例 group.finish(0) 模拟组退出确认。'''

    def __init__(self, job_id: str) -> None:
        self.id: str = job_id
        self.stdin: BytesIO = BytesIO()
        self.streams: dict[str, BinaryIO] = {'stdin': self.stdin}
        self.writers: dict[str, BinaryIO] = {}
        self.done: Event = Event()
        self.started: Event = Event()
        self.stop: Event = Event()
        self.auto_exit: bool = True
        self.code: int = 0
        self.starts: int = 0

    def prepare(self, shell: Path, token: object | None, cwd: Path, command: str) -> None:
        '''建立独立管道，示例 group.writers['stdout'].write(b'x')。'''
        for name in ('stdout', 'stderr'):
            read, write = os.pipe()
            self.streams[name] = os.fdopen(read, 'rb', 0)
            self.writers[name] = os.fdopen(write, 'wb', 0)

    def resume(self) -> None:
        '''标记执行启动，可据 starts 确认总次数。'''
        self.starts += 1
        self.started.set()

    def finish(self, code: int) -> None:
        '''关闭两个写端，之后才标记进程组为空。'''
        self.code = code
        for writer in self.writers.values():
            writer.close()
        self.done.set()

    def wait_group(self) -> int:
        '''模拟 Windows 提供整组退出确认。'''
        self.done.wait()
        return self.code

    def terminate(self) -> None:
        '''登记终止请求。测试可以延迟真正退出。'''
        self.stop.set()
        if self.auto_exit:
            self.finish(1)

    def empty(self) -> bool:
        return self.done.is_set()

    def confirm_termination(self) -> bool:
        self.terminate()
        return self.done.is_set()

    def close(self) -> None:
        '''释放所有终态流，示例 group.close()。'''
        for stream in self.streams.values():
            stream.close()


class RuntimeTests(TestCase):
    '''以同步事件控制状态竞争，示例 unittest discover -s tests -p test_sandbox_processes.py。'''

    def setUp(self) -> None:
        self.groups: dict[str, ControlledGroup] = {}
        self.runtime: ProcessRuntime = ProcessRuntime(self.factory, explicit_interactions=True)
        self.addCleanup(self.runtime.close_session, 'sid', 1)
        self.fake_path: Path = Path('fixture')

    def factory(self, job_id: str) -> ControlledGroup:
        '''保存作业真实对象，示例 self.groups[id].finish(0)。'''
        group = ControlledGroup(job_id)
        self.groups[job_id] = group
        return group

    def start(
        self, identifier: str, *, foreground: int = 0, hard: int = 5000,
        quiet: float | None = None, interrupt: Event | None = None,
    ) -> dict[str, object]:
        return self.runtime.run(
            'sid', '报价', 1, identifier, identifier, self.fake_path, None, self.fake_path,
            'fixture', foreground, hard, quiet, interrupt or Event(),
        )

    def wait(self, job_ids: list[str], mode: str = 'all', timeout: int = 1500) -> dict[str, object]:
        return self.runtime.wait('sid', 1, job_ids, mode, timeout, Event())

    def test_limits_time_validation_and_isolation(self) -> None:
        '''缩小真实配置验证两级名额、必填参数、边界和短时间预算均直接生效。'''
        with patch.multiple(
            cfg, MAX_RUNNING_JOBS=1, MAX_JOBS_PER_SESSION=1, JOB_MAX_YIELD_MS=10,
            JOB_MAX_TIMEOUT_MS=70, JOB_MAX_WAIT_MS=50, JOB_MAX_NO_CHANGE_SECONDS=0.2,
        ):
            cases = ({'foreground': 11}, {'hard': 71}, {'hard': 0}, {'quiet': True}, {'quiet': 1})
            for args in cases:
                with self.assertRaises(ProcessError):
                    self.start('invalid', **({'hard': 70} | args))
            self.assertFalse(self.groups)
            result = self.start('a', hard=65)
            self.assertEqual(result['wake_reason'], 'yield_timeout')
            with self.assertRaisesRegex(ProcessError, '名额'):
                self.start('other', hard=60)
            for owner, generation in (('sid', 2), ('minutes', 1)):
                with self.assertRaises(ProcessError):
                    self.runtime.read_output(owner, generation, 'a')
            with self.assertRaises(ProcessError):
                self.wait(['a'], timeout=51)
            self.assertEqual(self.wait(['a'], timeout=4)['wake_reason'], 'wait_timeout')
            self.assertTrue(self.groups['a'].stop.wait(1))
            self.assertTrue(self.runtime.close_session('sid', 1))
            end = self.runtime.get_status('sid', 1, 'a')
            self.assertEqual(end['status'], 'timed_out')
            self.assertTrue(end['process_group_exited'])

    def test_silence_delivery_generation_and_independent_waits(self) -> None:
        '''读取及输入不刷新静默。相同字节文本再次到达会产生新的可投递代次。'''
        with patch.object(cfg, 'JOB_DEFAULT_NO_CHANGE_SECONDS', 0.03):
            first = self.start('a', foreground=500)
        self.assertEqual(first['wake_reason'], 'no_change_timeout')
        self.assertIsNone(first['last_output_at'])
        self.assertEqual(first['output_generation'], 0)
        self.runtime.write_stdin('sid', 1, 'a', 'text')
        self.runtime.read_output('sid', 1, 'a')
        for timeout in (5, 12):
            result = self.runtime.wait('sid', 1, ['a'], 'all', timeout, Event(), {'a': 0})
            self.assertEqual(result['wake_reason'], 'wait_timeout')
        for generation, stream in enumerate(('stdout', 'stderr'), start=1):
            self.groups['a'].writers[stream].write(b'same')
            result = self.runtime.wait('sid', 1, ['a'], 'any', 500, Event(), {'a': generation - 1})
            self.assertEqual(result['wake_reason'], 'no_change_timeout')
            page = result['jobs'][0]
            self.assertEqual(page['output_generation'], generation)
            self.assertEqual(page[stream], 'same')
        with patch.object(cfg, 'JOB_NO_CHANGE_ENABLED', False):
            with self.assertRaises(ProcessError):
                self.start('b', quiet=0.02)
            self.assertIsNone(self.start('b')['no_change_timeout_seconds'])

    def test_output_truncation_and_unicode_tail(self) -> None:
        '''压低实际预算，收齐被分割的 UTF-8 尾部；双路均使用原全局游标。'''
        with patch.multiple(
            cfg, JOB_OUTPUT_MAX_CHARS=5, JOB_OUTPUT_PAGE_CHARS=2, JOB_OUTPUT_READ_BYTES=1,
        ):
            self.start('a')
            self.groups['a'].writers['stdout'].write('前后你好世界末'.encode())
            self.groups['a'].finish(0)
            page = self.wait(['a'])['jobs'][0]
            received = page['missing_range'], page['stdout'], page['next_cursor']
            self.assertEqual(received, ([0, 2], '你好', 4))
            self.assertEqual(self.runtime.read_output('sid', 1, 'a', 4)['stdout'], '世界')
            last = self.runtime.read_output('sid', 1, 'a', 6)
            self.assertEqual(last['stdout'], '末')
            self.assertFalse(last['has_more'])
            self.assertTrue(last['output_complete'])
            with self.assertRaises(ProcessError):
                self.runtime.read_output('sid', 1, 'a', 8)

    def test_interaction_any_all_and_stale_reply(self) -> None:
        '''用明确事件唤醒 all/any，拒绝向已提交或已过期的交互再输入。'''
        self.start('a')
        self.start('b')
        self.groups['a'].finish(0)
        self.assertEqual(self.wait(['a', 'b'], 'any')['wake_reason'], 'completed')
        req = self.runtime.report_interaction('sid', 1, 'b', '税费口径', ['含税', '未税'])
        result = self.wait(['a', 'b'], 'all')
        self.assertEqual(result['wake_reason'], 'interaction_required')
        self.runtime.write_stdin('sid', 1, 'b', '含税', req)
        self.assertEqual(self.groups['b'].stdin.getvalue(), '含税'.encode())
        self.assertEqual(self.wait(['a', 'b'], timeout=5)['wake_reason'], 'wait_timeout')
        with self.assertRaises(ProcessError):
            self.runtime.write_stdin('sid', 1, 'b', 'again', req)
        self.runtime.resolve_interaction('sid', 1, 'b', req, accepted=False)
        self.assertEqual(self.wait(['b'])['wake_reason'], 'interaction_required')
        self.runtime.resolve_interaction('sid', 1, 'b', req, accepted=True)
        self.runtime.report_interaction('sid', 1, 'b', '新请求')
        with self.assertRaises(ProcessError):
            self.runtime.write_stdin('sid', 1, 'b', 'old', req)
        self.groups['b'].finish(0)

    def test_pause_and_lost_exit_confirmation(self) -> None:
        '''暂停只解除原前台等待；未确认整组退出时保留作业名额。'''
        started = Event()
        interrupt = Event()

        def receive(event: dict[str, object]) -> None:
            if event['type'] == 'JOB_STARTED':
                started.set()

        self.runtime.subscribe_events('sid', 1, receive)
        with ThreadPoolExecutor() as workers:
            future = workers.submit(self.start, 'a', foreground=1000, interrupt=interrupt)
            self.assertTrue(started.wait(1))
            interrupt.set()
            self.runtime.wake()
            self.assertEqual(future.result()['wake_reason'], 'interrupted')
        group = self.groups['a']
        self.assertFalse(group.stop.is_set())
        self.assertEqual(group.starts, 1)
        group.auto_exit = False
        with patch.multiple(cfg, JOB_CLEANUP_TIMEOUT_SECONDS=0.02, MAX_RUNNING_JOBS=1):
            current = self.runtime.cancel('sid', 1, 'a')
            self.assertEqual(current['status'], 'state_unknown')
            self.assertFalse(current['process_group_exited'])
            with self.assertRaisesRegex(ProcessError, '名额'):
                self.start('b')
            self.assertFalse(self.runtime.close_session('sid', 1))
            group.finish(1)
        self.assertTrue(self.runtime.close_session('sid', 1))
        self.assertEqual(self.runtime.get_status('sid', 1, 'a')['status'], 'cancelled')

    def test_retention_respects_configured_count_and_ttl(self) -> None:
        '''缩小终态容量和期限，旧作业不能借相同的内部引用操作新作业。'''
        self.start('a')
        self.groups['a'].finish(0)
        self.wait(['a'])
        self.start('b')
        self.groups['b'].finish(0)
        self.wait(['b'])
        with patch.object(cfg, 'JOB_COMPLETED_MAX_ENTRIES', 1):
            self.assertEqual([s['job_id'] for s in self.runtime.list_jobs('sid', 1)], ['b'])
        with patch.object(cfg, 'JOB_COMPLETED_TTL_SECONDS', 0):
            self.assertEqual(self.runtime.list_jobs('sid', 1), [])

    def test_failed_start_resources_are_reconciled_before_slot_release(self) -> None:
        '''在挂起创建之后注入异常，清理未确认期间保留额度；复核成功后才允许关闭。'''
        failed = ControlledGroup('a')
        failed.auto_exit = False

        def prepare(shell: Path, token: object | None, cwd: Path, command: str) -> None:
            '''模拟已建立组与管道，但不能恢复线程。'''
            ControlledGroup.prepare(failed, shell, token, cwd, command)
            raise OSError('管道准备失败')

        with patch.object(failed, 'prepare', prepare), patch.multiple(
            cfg, JOB_CLEANUP_TIMEOUT_SECONDS=0.02, MAX_RUNNING_JOBS=1,
        ):
            self.runtime = ProcessRuntime(lambda job_id: failed)
            first = self.start('a')
            self.assertEqual(first['status'], 'state_unknown')
            self.assertEqual(failed.starts, 0)
            with self.assertRaisesRegex(ProcessError, '名额'):
                self.start('b')
            self.assertFalse(self.runtime.close_session('sid', 1))
            failed.auto_exit = True
            self.assertTrue(self.runtime.close_session('sid', 1))
            self.assertTrue(all(stream.closed for stream in failed.streams.values()))

    def test_uncertain_input_is_not_submitted_to_current_request_twice(self) -> None:
        '''部分输入已写入但回执失败时，不让同一个明确请求接受第二次自动提交。'''
        self.start('a')
        group = self.groups['a']
        interaction = self.runtime.report_interaction('sid', 1, 'a', '继续吗')
        with patch.object(group.stdin, 'flush', side_effect=OSError('回执中断')):
            with self.assertRaises(ProcessError) as caught:
                self.runtime.write_stdin('sid', 1, 'a', 'Y', interaction)
        self.assertEqual(caught.exception.code, 'INPUT_STATE_UNKNOWN')
        with self.assertRaises(ProcessError):
            self.runtime.write_stdin('sid', 1, 'a', 'Y', interaction)
        self.assertEqual(group.stdin.getvalue(), b'Y')

    @skipUnless(os.name == 'nt', '需要真实的 CancelSynchronousIo')
    def test_unclosed_output_alias_is_marked_incomplete(self) -> None:
        '''用宿主持有的额外写句柄注入无 EOF 故障，组退出后中断对应的尾读线程。'''
        from agent_org.sandbox.windows_process import WindowsProcess
        self.start('a')
        group = self.groups['a']
        with patch.object(group, 'interrupt_pipe', WindowsProcess.interrupt_pipe.__get__(group),
                          create=True), patch.object(cfg, 'JOB_CLEANUP_TIMEOUT_SECONDS', 0.06):
            try:
                # 退出信号已确认，但两个管道的复制写端故意保持打开。
                group.done.set()
                final = self.wait(['a'])['jobs'][0]
                self.assertEqual(final['status'], 'succeeded', final)
                self.assertTrue(final['process_group_exited'])
                self.assertFalse(final['output_complete'])
            finally:
                group.finish(0)


@skipUnless(os.name == 'nt', '需要 Windows Job Object')
class WindowsRuntimeTests(TestCase):
    '''使用机器实际安装的两种 PowerShell、独立 Job Object 与一次性工作目录。'''

    def setUp(self) -> None:
        self.stack: ExitStack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root: Path = Path(self.stack.enter_context(TemporaryDirectory()))
        self.runtime: ProcessRuntime = ProcessRuntime()
        self.stack.callback(self.runtime.close_session, 'native', 1)

    def shells(self) -> list[Path]:
        result = [Path(path) for name in ('pwsh', 'powershell') if (path := shutil.which(name))]
        if not result:
            self.skipTest('未安装所选 PowerShell')
        return result

    def start(
        self, runtime: ProcessRuntime, shell: Path, command: str, foreground: int = 5000,
    ) -> dict[str, object]:
        job = uuid4().hex
        return runtime.run(
            'native', '测试', 1, job, job, shell, None, self.root, command,
            foreground, 15000, None, Event(),
        )

    def test_actual_scripts_input_and_independent_streams(self) -> None:
        '''两个后端都保留中文、引号和换行；普通提示不会伪装成结构化交互。'''
        for shell in self.shells():
            with self.subTest(shell=shell.name):
                probe_id = 'probe-' + uuid4().hex
                self.runtime.probe(shell, None, self.root, probe_id=probe_id)
                self.assertTrue(self.runtime.recover_job(probe_id))
                script = (
                    "using namespace System\n"
                    "$name = '报价 空格'\n"
                    "[Console]::WriteLine($name)\n"
                    "[Console]::Error.WriteLine('日志 Y/n')\n"
                    "$answer=[Console]::ReadLine()\n"
                    '[Console]::WriteLine("回复 $answer")\nexit 7'
                )
                start = self.start(self.runtime, shell, script, 30)
                job = start['job_id']
                self.assertFalse(start['interaction_required'])
                self.runtime.write_stdin('native', 1, job, '含税\n')
                page = self.runtime.wait('native', 1, [job], 'all', 5000, Event())['jobs'][0]
                self.assertEqual(page['exit_code'], 7, page)
                self.assertIn('报价 空格', page['stdout'])
                self.assertIn('回复 含税', page['stdout'])
                self.assertEqual(page['stderr'].strip(), '日志 Y/n')

    def test_cancel_group_after_primary_exits(self) -> None:
        '''主进程已退出而子进程仍在组内时，取消后核验子进程句柄也已发出信号。'''
        import win32api
        import win32con
        import win32event
        shell = self.shells()[0]
        script = (
            "$child = Start-Process -FilePath (Get-Process -Id $PID).Path "
            "-WindowStyle Hidden -PassThru -ArgumentList '-NoProfile -Command Start-Sleep 30'\n"
            "Write-Output $child.Id"
        )
        result = self.start(self.runtime, shell, script, 1500)
        self.assertEqual(result['status'], 'running', result)
        pid = int(result['stdout'].strip())
        process = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
        self.addCleanup(process.Close)
        self.assertEqual(win32event.WaitForSingleObject(process, 0), win32event.WAIT_TIMEOUT)
        self.runtime.cancel('native', 1, result['job_id'])
        self.assertTrue(self.runtime.close_session('native', 1))
        self.assertEqual(win32event.WaitForSingleObject(process, 0), win32event.WAIT_OBJECT_0)
        self.assertTrue(self.runtime.recover_job(result['job_id']))

    def test_structured_host_choices_readline_and_credentials(self) -> None:
        '''为两个实际 PowerShell 版本构建隔离 Host，核验选择题与拒绝凭据输入。'''
        source = Path(__file__).resolve().parents[1] / 'src/agent_org/sandbox/process_host.cs'
        for shell in self.shells():
            with self.subTest(shell=shell.name):
                assembly = self.root / ('AgentOrg.TestHost.' + shell.stem + '.dll')
                subprocess.run(
                    [str(shell), '-NoLogo', '-NoProfile', '-NonInteractive', '-Command',
                     "$ErrorActionPreference='Stop'\n"
                     'Add-Type -Path $env:AGENTORG_TEST_CS -OutputAssembly $env:AGENTORG_TEST_DLL'],
                    env=dict(
                        os.environ, AGENTORG_TEST_CS=str(source), AGENTORG_TEST_DLL=str(assembly),
                    ),
                    check=True, capture_output=True, timeout=30,
                )
                runtime = ProcessRuntime(host_assembly=assembly)
                self.stack.callback(runtime.close_session, 'native', 1)
                runtime.probe(shell, None, self.root)
                script = (
                    "$choices = [Management.Automation.Host.ChoiceDescription[]] @('&Yes', '&No')\n"
                    "$index=$Host.UI.PromptForChoice('选择','税费', $choices,0)\n"
                    "$answer=Read-Host '内容'\nWrite-Output \"$index/$answer\""
                )
                first = self.start(runtime, shell, script)
                self.assertTrue(first['interaction_required'], first)
                self.assertEqual(first['choices'], ['&Yes', '&No'])
                jid, rid = first['job_id'], first['interaction_id']
                runtime.write_stdin('native', 1, jid, 'N', rid)
                second = runtime.wait('native', 1, [jid], 'all', 5000, Event())['jobs'][0]
                self.assertIn('内容', second['prompt'])
                with self.assertRaises(ProcessError):
                    runtime.write_stdin('native', 1, jid, '重复', rid)
                runtime.write_stdin('native', 1, jid, '中文', second['interaction_id'])
                final = runtime.wait('native', 1, [jid], 'all', 5000, Event())['jobs'][0]
                self.assertEqual(final['stdout'].strip(), '1/中文', final)
                secure = self.start(runtime, shell, '$Host.UI.ReadLineAsSecureString()')
                self.assertFalse(secure['interaction_required'])
                self.assertEqual(secure['status'], 'failed')
