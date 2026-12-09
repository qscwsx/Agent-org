'''用独立 NTFS 工作区验证受限 PowerShell 的实际文件边界、语言模式和明确交互。'''

from __future__ import annotations

from contextlib import ExitStack, closing
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from agent_org.harness import configuration as cfg
from agent_org.sandbox.processes import ProcessRuntime
from agent_org.sandbox.windows_security import SecurityContext, WorkspaceSecurity


@skipUnless(os.name == 'nt', '需要 Windows 的令牌、MIC 和 NTFS')
class NativeBoundaryTests(TestCase):
    '''在两块临时目录上运行三种绑定。示例：unittest discover -s tests -p test_sandbox_process_boundary.py。'''

    def setUp(self) -> None:
        '''每个测试独立创建两个受管目录、程序集目录及私有状态库。'''
        self.stack: ExitStack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base: Path = Path(self.stack.enter_context(TemporaryDirectory()))
        self.left: Path = self.directory('报价 工作区')
        self.right: Path = self.directory('纪要 工作区')
        self.trusted: Path = self.directory('宿主程序')
        self.security: WorkspaceSecurity = WorkspaceSecurity(self.base / '私有记录')
        self.runtime: ProcessRuntime = ProcessRuntime()

    def directory(self, name: str) -> Path:
        '''仅给本测试创建的专用目录设置显式宿主身份与系统 ACL。'''
        import win32api
        import win32con
        import win32security as security
        path = self.base / name
        path.mkdir()
        token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        with closing(token):
            identity = security.GetTokenInformation(token, security.TokenUser)[0]
            user = security.ConvertSidToStringSid(identity)
        descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            f'D:P(A;OICI;FA;;;{user})(A;OICI;FA;;;SY)', 1,
        )
        security.SetNamedSecurityInfo(
            str(path), security.SE_FILE_OBJECT,
            security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, descriptor.GetSecurityDescriptorDacl(), None,
        )
        return path

    def bindings(self) -> tuple[SecurityContext, SecurityContext, SecurityContext]:
        '''保留共享的 Low 标签，观察两块工作区独立的能力 SID 与只读身份。'''
        writer = self.security.acquire('a', self.left, 'workspace-write')
        self.stack.callback(self.security.release, 'a')
        other = self.security.acquire('b', self.right, 'workspace-write')
        self.stack.callback(self.security.release, 'b')
        reader = self.security.acquire('review', self.left, 'read-only')
        self.stack.callback(self.security.release, 'review')
        return writer, other, reader

    def invoke(
        self, runtime: ProcessRuntime, context: SecurityContext, shell: Path, script: str,
        foreground: int = 5000,
    ) -> dict[str, object]:
        job_id = uuid4().hex
        self.stack.callback(runtime.close_session, context.session_id, 1)
        return runtime.run(
            context.session_id, '验收', 1, job_id, job_id, shell, context.token, context.workspace,
            script, foreground, 15000, None, Event(),
        )

    def shells(self) -> list[Path]:
        shells = [Path(path) for name in ('pwsh', 'powershell') if (path := shutil.which(name))]
        if not shells:
            self.skipTest('本机未安装 PowerShell')
        return shells

    def test_environment_inheritance(self) -> None:
        '''用虚构变量验证 all 模式。例如只读 PowerShell 也收到启动时的中文值。'''
        _, _, reader = self.bindings()
        with patch.dict(os.environ, {'AGENTORG_TEST_INHERIT': '报价 样例'}):
            result = self.invoke(self.runtime, reader, self.shells()[0], '$env:AGENTORG_TEST_INHERIT')
        self.assertEqual(result['exit_code'], 0, result)
        self.assertEqual(result['stdout'].strip(), '报价 样例')

    def test_environment_config_validation(self) -> None:
        '''在临时目录模拟旧部署和非法配置，例如 inherit 填 none 时拒绝构造启动环境。'''
        config = self.base / 'sandbox.toml'
        with patch.object(cfg, 'SANDBOX_CONFIG_PATH', config), patch.dict(
            os.environ, {'AGENTORG_TEST_INHERIT': '样例'}, clear=True,
        ):
            self.assertEqual(cfg.sandbox_process_environment(), {'AGENTORG_TEST_INHERIT': '样例'})
            for field in ('inherit = "none"', 'inherit = true', 'other = "all"'):
                with self.subTest(field=field):
                    config.write_text('[sandbox.environment]\n' + field, encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, r'sandbox\.environment\.inherit'):
                        cfg.sandbox_process_environment()

    def test_write_rename_delete_and_cross_workspace_protection(self) -> None:
        '''分别核验正常写入、同标签跨目录删除及只读重命名/创建拒绝，确认磁盘原文。'''
        for workspace in (self.left, self.right):
            (workspace / '保留.txt').write_text('原文', encoding='utf-8-sig')
        writer, other, reader = self.bindings()
        full = self.security.acquire('full', self.left, 'full-access')
        self.stack.callback(self.security.release, 'full')
        operation = (
            "$ErrorActionPreference='Stop'\n"
            "Set-Content -LiteralPath '新文件.txt' -Value '改变'\n"
            "Move-Item -LiteralPath '新文件.txt' -Destination '已改名.txt'\n"
            "Remove-Item -LiteralPath '已改名.txt'\n'完成'"
        )
        # HResult 检查和本机文件检查分别排除文件不存在、语法错误和假成功。
        guarded = (
            "$ErrorActionPreference='Stop'\ntry { %s; 'unexpected' } catch {\n"
            "$ex=$_.Exception; while ($ex -and $ex.HResult -ne -2147024891) "
            "{ $ex=$ex.InnerException }; if (!$ex) { throw }; '拒绝' }"
        )
        for shell in self.shells():
            with self.subTest(shell=shell.name):
                for context in (writer, other, full):
                    result = self.invoke(self.runtime, context, shell, operation)
                    self.assertEqual(result['stdout'].strip(), '完成', result)
                    self.assertEqual(result['exit_code'], 0)
                for context, external in ((writer, self.right), (other, self.left)):
                    target = str(external / '保留.txt').replace("'", "''")
                    result = self.invoke(
                        self.runtime, context, shell, guarded % f"Remove-Item '{target}'",
                    )
                    self.assertEqual(result['stdout'].strip(), '拒绝', result)
                    self.assertEqual((external / '保留.txt').read_text(encoding='utf-8-sig'), '原文')
                # 启动另一份同版本 PowerShell，子进程保留原绑定的令牌和访问边界。
                executable = "'" + str(shell).replace("'", "''") + "'"
                child_script = (
                    f"& {executable} -NoProfile -Command 'try {{ "
                    "Set-Content -LiteralPath child.txt -Value child -ErrorAction Stop; exit 0 "
                    "} catch { $ex=$_.Exception; while ($ex -and $ex.HResult -ne -2147024891) "
                    "{ $ex=$ex.InnerException }; if ($ex) {exit 51}; exit 52 }'\nexit $LASTEXITCODE"
                )
                child = self.invoke(self.runtime, writer, shell, child_script)
                self.assertEqual(child['exit_code'], 0, child)
                (self.left / 'child.txt').unlink()
                denied = self.invoke(self.runtime, reader, shell, child_script)
                self.assertEqual(denied['exit_code'], 51, denied)
                self.assertFalse((self.left / 'child.txt').exists())
                for action in (
                    "Set-Content '新文件.txt' '改变'",
                    "Set-Content '保留.txt' '改变'",
                    "Rename-Item '保留.txt' '已改名.txt'",
                    "Remove-Item '保留.txt'",
                ):
                    result = self.invoke(self.runtime, reader, shell, guarded % action)
                    self.assertEqual(result['stdout'].strip(), '拒绝', result)
                self.assertEqual((self.left / '保留.txt').read_text(encoding='utf-8-sig'), '原文')
                self.assertFalse((self.left / '新文件.txt').exists())
                self.assertFalse((self.left / '已改名.txt').exists())

    def test_host_retains_restricted_language_and_unicode(self) -> None:
        '''两个受限模式沿用相同 PowerShell 的语言策略，验证真实 Read-Host 交互及中文回执。'''
        writer, _, reader = self.bindings()
        source = Path(__file__).resolve().parents[1] / 'src/agent_org/sandbox/process_host.cs'
        for shell in self.shells():
            assembly = self.trusted / ('AgentOrg.TestHost.' + shell.stem + '.dll')
            subprocess.run(
                [str(shell), '-NoLogo', '-NoProfile', '-NonInteractive', '-Command',
                 "$ErrorActionPreference='Stop'\n"
                 'Add-Type -Path $env:AGENTORG_TEST_CS -OutputAssembly $env:AGENTORG_TEST_DLL'],
                env=dict(os.environ, AGENTORG_TEST_CS=str(source), AGENTORG_TEST_DLL=str(assembly)),
                check=True, capture_output=True, timeout=30,
            )
            for context in (reader, writer):
                with self.subTest(shell=shell.name, profile=context.profile):
                    raw = self.invoke(
                        self.runtime, context, shell,
                        "'MODE:' + $ExecutionContext.SessionState.LanguageMode\n'中文🙂'",
                    )
                    self.assertIn('中文🙂', raw['stdout'], raw)
                    language = raw['stdout'].splitlines()[0]
                    runtime = ProcessRuntime(host_assembly=assembly)
                    runtime.probe(shell, context.token, context.workspace)
                    first = self.invoke(
                        runtime, context, shell,
                        "$name=Read-Host '选择'\n"
                        "'MODE:' + $ExecutionContext.SessionState.LanguageMode\n"
                        "Write-Error ('错误：' + $name) -ErrorAction Continue\n'报价：' + $name",
                    )
                    self.assertTrue(first['interaction_required'], first)
                    runtime.write_stdin(
                        context.session_id, 1, first['job_id'], '含税🙂', first['interaction_id'],
                    )
                    final = runtime.wait(
                        context.session_id, 1, [first['job_id']], 'all', 5000, Event(),
                    )['jobs'][0]
                    self.assertIn(language, final['stdout'], final)
                    self.assertIn('报价：含税🙂', final['stdout'])
                    self.assertIn('错误：含税🙂', final['stderr'])
