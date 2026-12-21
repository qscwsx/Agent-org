"""用正式工具清单和隔离沙箱检查独立调用，不创建宿主、Worker 或模型循环。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.capabilities.tools.builtin import sandbox_definitions
from agent_org.harness.capabilities.tools.builtin.common.view_image import (
    ScreenshotSource, bind_view_image,
)
from agent_org.harness.context.messages import ToolCall
from agent_org.harness.sandbox_tools import sandbox_binding
from agent_org.sandbox.session import TOOL_OPERATIONS

from test_sandbox_harness import _Binding


class IndependentSandboxTest(TestCase):
    """每个用例独占短编号库，两代模拟会话不共享授权。"""

    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root: Path = Path(folder.name)
        self.session: _Binding = _Binding(self.root, '甲')
        self.adapter: ToolAdapter = ToolAdapter(sandbox_definitions())

    def test_all_operations(self) -> None:
        """核对正式包装器转交的业务字段、调用号、短编号和凭证。"""
        calls = [
            ToolCall('读', 'read_file', {'path': '报价', 'offset': 1, 'max_bytes': 30}),
            ToolCall('写', 'write_file', {'path': '报价', 'content': '含税'}),
            ToolCall('启动', 'powershell', {
                'command': 'echo mock', 'timeout_ms': 1000, 'yield_time_ms': 0,
            }),
            ToolCall('列表', 'list_jobs', {}),
            ToolCall('输出', 'read_job_output', {'job_id': 1, 'cursor': 3}),
            ToolCall('输入', 'write_stdin', {'job_id': 1, 'input': '确认'}),
            ToolCall('等待', 'wait_job', {'job_ids': [1], 'wait_mode': 'all'}),
            ToolCall('终止', 'cancel_job', {'job_id': 1}),
        ]
        session = self.session
        snap = self.adapter.snapshot()
        self.assertEqual(set(snap.schemas()), set(TOOL_OPERATIONS))
        with (
            sandbox_binding(session, snap.specs) as binding,
            patch.object(session, 'execute', wraps=session.execute) as execute,
        ):
            results = self.adapter.execute_tool_calls(
                calls, binding=binding, snapshot=snap,
                auth={c.id: session.session_id for c in calls},
            )
        self.assertEqual([m.tool_call_id for m in results], [c.id for c in calls])
        self.assertEqual(execute.call_count, len(calls))
        for call, sent, result in zip(calls, execute.call_args_list, results, strict=True):
            with self.subTest(tool=call.name):
                self.assertEqual(sent.args[0], call.name)
                self.assertEqual(sent.args[2], call.id)
                self.assertEqual(sent.kwargs['auth'], session.session_id)
                expected = dict(call.arguments)
                if 'job_id' in expected:
                    expected['job_id'] = session.job
                if 'job_ids' in expected:
                    expected['job_ids'] = [session.job]
                self.assertEqual(sent.args[1], expected)
                self.assertNotIn('error', result.content)
                self.assertNotIn(session.session_id, str(result.content))
        self.assertEqual(results[2].content['job_id'], 1)
        self.assertEqual(results[3].content['jobs'][0]['job_id'], 1)
        self.assertFalse(session.closed)
        self.assertEqual(session.events, [])

    def test_missing_expired_and_cross_session(self) -> None:
        """不借用已挂载凭证，错代或跨会话身份由目标沙箱拒绝。"""
        session = self.session
        other = _Binding(self.root, '乙')
        call = ToolCall('请求', 'read_file', {'path': '模拟.txt'})
        unbound, = self.adapter.execute_tool_calls([call], auth=other.session_id)
        self.assertEqual(unbound.content['error']['code'], 'PERMISSION_DENIED')
        with (
            sandbox_binding(session, self.adapter.snapshot().specs) as binding,
            patch.object(session, 'admission', wraps=session.admission) as check,
        ):
            for credential in (None, '失效', other.session_id):
                result, = self.adapter.execute_tool_calls(
                    [call], auth=credential, binding=binding,
                )
                self.assertEqual(result.content['error']['message'], '测试凭证不匹配')
                check.assert_called_with(credential)
            self.assertEqual(check.call_count, 3)
        self.assertFalse(session.calls)
        self.assertFalse(other.calls)

    def test_frozen_writes_and_bad_arguments(self) -> None:
        """批内只为合法调用固定版本，缺凭证的调用不会写入。"""
        args = {'path': '报价', 'content': '原文'}
        calls = [
            ToolCall('改一', 'write_file', args),
            ToolCall('改二', 'write_file', args),
            ToolCall('无凭证', 'write_file', args),
            ToolCall('伪造', 'write_file', {**args, 'auth': '模型值'}),
        ]
        session = self.session
        session.condition = '读取时'
        with (
            sandbox_binding(session, self.adapter.snapshot().specs) as binding,
            patch.object(session, 'freeze_write', wraps=session.freeze_write) as freeze,
        ):
            results = self.adapter.execute_tool_calls(
                calls, binding=binding, auth={'改一': session.session_id, '改二': session.session_id},
            )
        self.assertEqual(freeze.call_count, 2)
        self.assertEqual(session.written, ['读取时', '读取时'])
        self.assertEqual(results[2].content['error']['code'], 'PERMISSION_DENIED')
        self.assertEqual(results[3].content['error']['code'], 'INVALID_TOOL_ARGUMENTS')

    def test_parallel_bindings(self) -> None:
        """同一目录的两个并发调用号相同，入口和身份仍只属于当前会话。"""
        barrier = Barrier(2)
        sessions = [self.session, _Binding(self.root, '乙')]
        snap = self.adapter.snapshot()

        def run(session: _Binding) -> str:
            call = ToolCall('相同编号', 'read_file', {'path': session.binding.agent_id})
            with sandbox_binding(session, snap.specs) as binding:
                barrier.wait(timeout=5)
                item, = self.adapter.execute_tool_calls(
                    [call], binding=binding, snapshot=snap, auth=session.session_id,
                )
                return item.content['content']

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(run, sessions)), ['报价正文', '报价正文'])
        for session in sessions:
            self.assertEqual(session.calls[0][1]['path'], session.binding.agent_id)

    def test_closed_binding_cannot_affect_an_independent_call(self) -> None:
        """退出后的入口不能用于原工具，独立调用仍能结算，原会话可再次接入。"""
        def echo(text: str) -> str:
            """原样返回文本。"""
            return text

        tools = ToolAdapter([*sandbox_definitions(), echo])
        snap = tools.snapshot()
        session = self.session
        with sandbox_binding(session, snap.specs) as previous:
            with self.assertRaisesRegex(ValueError, 'ALREADY_BOUND'):
                with sandbox_binding(session, snap.specs):
                    self.fail('同一绑定不能同时接入两次')
        calls = [
            ToolCall('读', 'read_file', {'path': '测试'}),
            ToolCall('普通', 'echo', {'text': '保留'}),
        ]
        denied, normal = tools.execute_tool_calls(
            calls, auth={'读': session.session_id}, binding=previous,
        )
        self.assertEqual(denied.content['error']['code'], 'BATCH_PREPARATION_FAILED')
        self.assertEqual(normal.content, '保留')
        self.assertFalse(session.calls)
        with sandbox_binding(session, snap.specs) as current:
            read, = tools.execute_tool_calls(
                calls[:1], auth=session.session_id, binding=current,
            )
            self.assertTrue(read.content['success'])

    def test_image_source(self) -> None:
        """同一路径存在有效图片时，受控读取被拒也不能回退到本地文件。"""
        directory = self.root / 'screenshots'
        directory.mkdir()
        picture = directory / 'quote.png'
        Image.new('RGB', (1, 1)).save(picture)
        path = '/workspace/evidence/screenshots/quote.png'
        call = ToolCall('图', 'view_image', {'path': path})
        image = bind_view_image(ScreenshotSource(self.root, True))
        adapter = ToolAdapter([image])
        local, = adapter.execute_tool_calls([call])
        self.assertTrue(local.content['success'])
        session = self.session
        with (
            sandbox_binding(session, adapter.snapshot().specs) as binding,
            patch.object(session, 'read_image_bytes', wraps=session.read_image_bytes) as read,
        ):
            denied, = adapter.execute_tool_calls(
                [call], binding=binding, auth=session.session_id,
            )
            self.assertEqual(denied.content['error']['code'], 'IMAGE_READ_DENIED')
            self.assertEqual(read.call_args.kwargs['auth'], session.session_id)
            read.return_value = picture.read_bytes()
            accepted, = adapter.execute_tool_calls(
                [call], binding=binding, auth=session.session_id,
            )
            self.assertEqual(accepted.content['data']['path'], path)
