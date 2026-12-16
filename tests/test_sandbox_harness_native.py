'''用隔离 PowerShell Host 与固定模型回放串联进程事件、短编号和协议收件确认。'''
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import patch

from agent_org.host import Host
from agent_org.harness.context.messages import ToolCall, ToolMessage, UserMessage
from agent_org.harness.sandbox_tools import SandboxTools
from agent_org.harness.session import ConversationSession
from agent_org.sandbox import PermissionProfile, SandboxManager, SessionBinding
from agent_org.sandbox.processes import ProcessRuntime
from test_sandbox_harness import _Replay


@skipUnless(os.name == 'nt' and shutil.which('powershell.exe'), '原生交互联调需要 Windows PowerShell')
class NativeHarnessTest(TestCase):
    '''使用 Windows Job、真实管道、工具适配器和离线模型。示例：运行本类检查整条送达路径。'''

    def test_native_notification_input_and_quiet_wait(self) -> None:
        '''实际 Read-Host 在前台返回后提问，并验证另一作业静默软超时只解除一次等待。'''
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / '测试工作区'
            workspace.mkdir()
            source = Path(__file__).resolve().parents[1] / 'src/agent_org/sandbox/process_host.cs'
            assembly = root / 'AgentOrg.TestHost.dll'
            shell = Path(shutil.which('powershell.exe'))
            subprocess.run(
                [str(shell), '-NoLogo', '-NoProfile', '-NonInteractive', '-Command',
                 "$ErrorActionPreference='Stop'\n"
                 'Add-Type -Path $env:AGENTORG_TEST_CS -OutputAssembly $env:AGENTORG_TEST_DLL'],
                env=dict(os.environ, AGENTORG_TEST_CS=str(source), AGENTORG_TEST_DLL=str(assembly)),
                check=True, capture_output=True, timeout=30,
            )
            runtime = ProcessRuntime(host_assembly=assembly)
            with SandboxManager(root / '私有状态', runtime=runtime) as manager:
                session = manager.open_session(SessionBinding(
                    '采购', '报价', '报价员', workspace, PermissionProfile.FULL_ACCESS,
                    operations={'command.run': 'allow'}, powershell='5.1',
                ))
                host = Host(sandbox_directory=None)
                adapter = host.tools
                notified = Event()
                receive = SandboxTools.event

                def observe(tools: SandboxTools, event: dict[str, object]) -> None:
                    '''先执行真正的订阅者再释放测试屏障。例如等后台交互入队后才构造下一请求。'''
                    receive(tools, event)
                    if event['type'] == 'INTERACTION_REQUIRED':
                        notified.set()

                with patch.object(SandboxTools, 'event', observe):
                    state = host.open_worker(session.binding.agent_id)
                    state.attach_sandbox(manager, auth=session.session_id)
                conversation = ConversationSession('核实报价', root / 'chat.jsonl')
                start = ToolCall('启动', 'powershell', {
                    'command': "while (-not (Test-Path 'ask')) { Start-Sleep -Milliseconds 25 }\n"
                               "$answer = Read-Host '税费口径'\n'已确认：' + $answer",
                    'yield_time_ms': 0, 'timeout_ms': 20000, 'purpose': '收集口径',
                })
                send = ToolCall('答复', 'write_stdin', {
                    'job_id': 1, 'interaction_id': 1, 'input': '含税', 'purpose': '提交已定口径',
                })
                wait = ToolCall('等结束', 'wait_job', {
                    'job_ids': [1], 'wait_mode': 'all', 'wait_timeout_ms': 12000, 'purpose': '收取输出',
                })
                script = _Replay([start, send, wait, None])

                def await_question() -> list[UserMessage]:
                    '''前台返回后开放触发文件，等真实事件送达。示例：on_tool_results=await_question。'''
                    if not notified.is_set():
                        (workspace / 'ask').touch()
                        self.assertTrue(notified.wait(10))
                    return []

                try:
                    conversation.run('开始', model=script, adapter=adapter, state=state, cancel_event=Event(),
                                     on_tool_results=await_question)
                    second = script.requests[1]
                    self.assertEqual(sum('待答交互' in str(m.get('content')) for m in second), 1)
                    self.assertIn('税费口径', second[-1]['content'])
                    self.assertEqual([item.content for item in conversation.history
                                      if isinstance(item, ToolMessage)][-1]['jobs'][0]['stdout'].strip(), '已确认：含税')

                    silent = ToolCall('静默启动', 'powershell', {
                        'command': "while (-not (Test-Path 'finish')) { Start-Sleep -Milliseconds 25 }",
                        'yield_time_ms': 5000, 'timeout_ms': 15000, 'no_change_timeout_seconds': 0.1,
                        'purpose': '等候本地事件',
                    })
                    brief = ToolCall('静默再等', 'wait_job', {
                        'job_ids': [2], 'wait_mode': 'any', 'wait_timeout_ms': 35, 'purpose': '检查状态',
                    })
                    ending = ToolCall('最终确认', 'wait_job', {
                        'job_ids': [2], 'wait_mode': 'all', 'wait_timeout_ms': 8000, 'purpose': '确认退出',
                    })
                    another = _Replay([silent, brief, ending, None])

                    def finish_silent() -> list[UserMessage]:
                        '''在短等实际返回后结束静默程序，作业不靠软超时终止。'''
                        if len(another.requests) == 2:
                            (workspace / 'finish').touch()
                        return []

                    conversation.run('核对静默', model=another, adapter=adapter, state=state, cancel_event=Event(),
                                     on_tool_results=finish_silent)
                    results = {item.tool_call_id: item.content for item in conversation.history
                               if isinstance(item, ToolMessage)}
                    self.assertEqual(results['静默启动']['wake_reason'], 'no_change_timeout')
                    self.assertEqual(results['静默再等']['wake_reason'], 'wait_timeout')
                    self.assertTrue(results['最终确认']['jobs'][0]['process_group_exited'])
                finally:
                    host.close()
