'''用隔离账本、进程事件及固定模型回放验证工具目录、调度、送达和暂停续聊。'''
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Event
from time import perf_counter
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import httpx

from agent_org.host import Host
from agent_org.harness import configuration as cfg
from agent_org.harness.capabilities.tools import tool
from agent_org.harness.context.history import MessageHistory
from agent_org.harness.context.messages import (
    AssistantMessage, ToolCall, ToolMessage, UserMessage, message_record,
)
from agent_org.harness.model.base import ModelAdapter
from agent_org.harness.model.protocol_model import ProtocolModel
from agent_org.harness.model.protocols.common import Chunk, FunctionDelta, ToolDelta, chunk
from agent_org.harness.model.protocols.receipts import delivery_receipt
from agent_org.harness.sandbox_notifications import request_view
from agent_org.harness.sandbox_delivery import DeliveryLedger
from agent_org.harness.session import ConversationSession
from agent_org.harness.runtime import WorkerRuntime
from agent_org.sandbox.contracts import SandboxError
from agent_org.sandbox import operations as sandbox
from agent_org.sandbox.operations import permission_for


class _Binding:
    '''模拟已核验的宿主绑定。示例：_Binding(private, '报价').publish('JOB_NO_OUTPUT')。'''

    def __init__(self, private: Path, agent: str, generation: int = 1) -> None:
        '''创建独立作业和同步信号。示例：两个 Agent 分别持有自己的短编号 1。'''
        self.binding = SimpleNamespace(agent_id=agent, project_id='测试项目', task_id='测试事项')
        self.generation = generation
        self.session_id = f'内部绑定-{agent}-{generation}'
        self.manager = SimpleNamespace(
            state_directory=private, session={self.session_id: self}.__getitem__,
        )
        self.job = f'内部作业-{agent}-{generation}'
        self.operations = dict.fromkeys(
            ('fs.read', 'fs.write', 'command.run', 'command.input', 'command.control'), 'allow',
        )
        self.status: dict[str, object] = {
            'job_id': self.job, 'status': 'running', 'output_generation': 0,
            'last_no_change_notified_generation': None, 'interaction_required': False,
            'command': 'echo 测试', 'session_id': self.session_id,
        }
        self.condition: str | None = None
        self.written: list[object] = []
        self.reads: list[str] = []
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.events: list[Callable] = []
        self.interrupt_agent: Callable[[], None] = lambda: None
        self.approval_wait = nullcontext
        self.started = Event()
        self.interrupted = Event()
        self.block: str | None = None
        self.paused = False
        self.closed = False
        self._cv = Condition()
        self._active = 0
        self.replies: dict[str, dict[str, object]] = {}

    def describe(self) -> dict[str, object]:
        '''发布同一份授权与简短描述。示例：describe()['operations']。'''
        return {'operations': self.operations, 'model_description': '本次测试的已核实沙箱'}

    def subscribe_events(self, callback: Callable) -> Callable[[], None]:
        '''登记本会话事件监听。示例：dispose = subscribe_events(bound.event)。'''
        self.events.append(callback)
        return lambda: self.events.remove(callback)

    def publish(self, name: str) -> None:
        '''向已绑定的接收者报告结构化事实。示例：publish('INTERACTION_REQUIRED')。'''
        for listener in self.events:
            listener({'agent_id': self.binding.agent_id, 'session_id': self.session_id,
                      'binding_generation': self.generation, 'job_id': self.job, 'type': name})

    @contextmanager
    def dispatch_scope(self) -> Iterator[None]:
        '''计数真实在途回合。示例：暂停必须等 with dispatch_scope() 退出。'''
        with self._cv:
            if self.paused or self.closed:
                raise SandboxError('SESSION_INACTIVE', '绑定已暂停或关闭')
            self._active += 1
        try:
            yield
        finally:
            with self._cv:
                self._active -= 1
                self._cv.notify_all()

    def pause(self) -> str:
        '''暂停模型并等待归档。示例：pause() 返回 paused。'''
        self.paused = True
        self.interrupt_agent()
        with self._cv:
            if not self._cv.wait_for(lambda: self._active == 0, 5):
                raise AssertionError('暂停时旧回合未收尾')
        return 'paused'

    def resume(self) -> None:
        '''主动恢复。示例：resume() 后方可发起下一回合。'''
        self.paused = False
        self.interrupted.clear()

    @contextmanager
    def admission(self, auth: str) -> Iterator[None]:
        '''模拟服务端凭证核对。例如错代凭证在执行前返回权限拒绝。'''
        if auth != self.session_id:
            raise SandboxError('PERMISSION_DENIED', '测试凭证不匹配')
        with self.dispatch_scope():
            yield

    def interrupt_wait(self) -> None:
        '''只唤醒当前模拟等待。示例：宿主收到用户插话时调用。'''
        self.interrupted.set()

    def close(self) -> str:
        '''关闭该绑定。示例：重复 close() 返回 closed。'''
        self.closed = True
        return 'closed'

    def freeze_write(self, path: str) -> str | None:
        '''获取已交付版本。示例：freeze_write('报价')。'''
        return self.condition

    def freeze_writes(self) -> Callable[[str], str | None]:
        """同一批次的动态写入沿用准备时的版本。"""
        version = self.condition
        return lambda path: version

    def confirm_read(self, call: str) -> None:
        '''观测随真实送达生效。示例：confirm_read('r')。'''
        self.reads.append(call)
        self.condition = '已读版本'

    def get_status(self, identifier: str) -> dict[str, object]:
        '''按真实作业身份返回最新状态。示例：get_status(self.job)。'''
        if identifier != self.job:
            raise LookupError('该作业不属于本绑定')
        return deepcopy(self.status)

    def historical_status(self, session_id: str, identifier: str) -> dict[str, object] | None:
        '''模拟原生退出核实。示例：恢复可读回退出确认，旧引用仍失效。'''
        return {'job_id': identifier, 'status': 'cancelled', 'process_group_exited': True}

    def receipt(self, call: str) -> dict[str, object] | None:
        '''找到原调用的确认结果。示例：receipt('启动')。'''
        return self.replies.get(call)

    def read_image_bytes(self, path: Path, limit: int, *, auth: str) -> bytes:
        '''测试绑定未提供图片。例如模型若尝试读取则拒绝。'''
        raise PermissionError('本次回放没有截图输入')

    def execute(
        self, name: str, args: dict[str, object], call: str, *, auth: str, **options: object,
    ) -> dict[str, object]:
        '''记录真实入参并返回可控制的进程页。示例：invoke('read_job_output', args, call)。'''
        with self.admission(auth):
            if self.operations[permission_for(name)] == 'unavailable':
                return SandboxError('BACKEND_UNAVAILABLE', '模拟后端不可用').result()
            if self.operations[permission_for(name)] == 'deny':
                return SandboxError('PERMISSION_DENIED', '绑定禁止此操作').result()
        self.calls.append((name, args))
        if name == self.block:
            self.started.set()
            if not self.interrupted.wait(5):
                raise AssertionError('测试等待未收到解除信号')
        status = deepcopy(self.status)
        if name == 'read_file':
            result = {'success': True, 'exists': True, 'complete': True, 'content': '报价正文'}
        elif name == 'write_file':
            self.written.append(options['condition'])
            self.condition = '新版本'
            result = {'success': True, 'status': 'written'}
        elif name == 'list_jobs':
            result = {'jobs': [status]}
        elif name == 'wait_job':
            result = {'jobs': [status], 'wake_reason': 'interrupted' if name == self.block else 'wait_timeout'}
        elif name == 'powershell':
            result = {**status, 'wake_reason': 'interrupted' if name == self.block else 'yield_timeout'}
        else:
            if args['job_id'] != self.job:
                raise AssertionError('发生跨绑定派发')
            start = args.get('cursor', 0)
            result = {**status, 'start_cursor': start, 'next_cursor': start + 2,
                      'stdout': '结果', 'stderr': '', 'earliest_cursor': 0}
        self.replies[call] = deepcopy(result)
        return result


class _Replay:
    '''固定模型回放。示例：_Replay([ToolCall(...), None]) 生成一次工具调用后结束。'''

    _parse_tool_arguments = staticmethod(ModelAdapter._parse_tool_arguments)

    def __init__(self, steps: list[ToolCall | None]) -> None:
        '''指定有限响应序列。示例：_Replay([None]) 返回一个完整文本响应。'''
        self.steps = iter(steps)
        self.requests: list[list[dict[str, object]]] = []
        self.on_request_sent: Callable | None = None

    def bind_tools(self, functions: list[Callable]) -> _Replay:
        '''保存模型实际看到的工具。示例：bind_tools(snapshot.functions)。'''
        self.functions = functions
        return self

    def stream(self, history: MessageHistory) -> Iterator[Chunk]:
        '''记录真实请求视图并独立触发接收确认。示例：list(stream(history))。'''
        rows = [message_record(message) for message in history]
        self.requests.append(deepcopy(rows))
        if self.on_request_sent:
            self.on_request_sent({'messages': rows})
        call = next(self.steps)
        if call is None:
            yield chunk(text='完成', finish='stop')
        else:
            yield chunk(
                tool=ToolDelta(0, call.id, FunctionDelta(call.name, json.dumps(call.arguments))),
                finish='tool_calls',
            )


def replay_metrics(root: Path) -> dict[str, int | float]:
    '''回放四个确定动作和一次缺参修正，返回实际 HTTP 请求成本。例如 replay_metrics(private_dir)。'''
    session = _Binding(root, '固定报价模型')
    host = Host(sandbox_directory=None, functions=[])
    adapter = host.tools
    state = host.open_worker(session.binding.agent_id)
    state.attach_sandbox(session.manager, auth=session.session_id)
    script = [
        ('读取', 'read_file', {'path': '报价.md'}),
        ('保存', 'write_file', {'path': '报价.md', 'content': '统一含税'}),
        ('缺硬期限', 'powershell', {'command': 'echo 报价', 'yield_time_ms': 0}),
        ('已补期限', 'powershell', {'command': 'echo 报价', 'yield_time_ms': 0, 'timeout_ms': 1000}),
        ('读输出', 'read_job_output', {'job_id': 1}),
    ]
    bodies: list[dict[str, object]] = []
    sizes: list[int] = []

    def reply(request: httpx.Request) -> httpx.Response:
        '''仅从固定表生成合法 SSE 帧。示例：原样回放首次启动少一个必填字段的调用。'''
        index = len(bodies)
        bodies.append(json.loads(request.content))
        sizes.append(len(request.content))
        if index < len(script):
            call_id, name, args = script[index]
            arguments = dict(args, purpose='核对报价')
            delta = {'tool_calls': [{'index': 0, 'id': call_id, 'type': 'function', 'function': {
                'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False),
            }}]}
            finish = 'tool_calls'
        else:
            delta, finish = {'content': '已核对'}, 'stop'
        frame = {'id': 'fixed', 'object': 'chat.completion.chunk', 'model': 'fixed-replay',
                 'created': 0, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
        return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                              text='data: ' + json.dumps(frame) + '\n\ndata: [DONE]\n\n')

    model = ProtocolModel('fixture', 'fixed-replay', base_url='https://fixture.invalid/v1',
                          protocol='openai-completions', async_transport=httpx.MockTransport(reply))
    try:
        conversation = ConversationSession('处理报价', root / '固定回放.jsonl')
        start = perf_counter()
        final = conversation.run('读取并保存报价，运行检查后读取输出', adapter=adapter, state=state,
                                 model=model, cancel_event=Event())
        elapsed = perf_counter() - start
        results = {item.tool_call_id: item.content for item in conversation.history if isinstance(item, ToolMessage)}
        calls = Counter(name for name, _ in session.calls)
        first = [results[key] for key in ('读取', '保存', '缺硬期限', '读输出')]
        return {
            'logical_actions': len(first),
            'first_valid': sum(row.get('success') is not False for row in first),
            'schema_corrections': sum(row.get('error', {}).get('code') == 'INVALID_TOOL_ARGUMENTS'
                                      for row in results.values()),
            'duplicate_starts': max(0, calls['powershell'] - 1),
            'permission_denials': sum(row.get('error', {}).get('code') == 'PERMISSION_DENIED'
                                      for row in results.values()),
            'tasks_completed': int(final.content == '已核对' and results['读输出'].get('stdout') == '结果'
                                   and session.written == ['已读版本'] and calls['powershell'] == 1),
            'requests': len(bodies), 'elapsed_seconds': elapsed, 'request_bytes': sum(sizes),
            'context_bytes': sum(len(json.dumps(
                body['messages'], ensure_ascii=False, separators=(',', ':'),
            ).encode('utf-8')) for body in bodies),
        }
    finally:
        model.client.close()
        host.close()


class SandboxHarnessTest(TestCase):
    '''执行隔离的模型工具批次。示例：python -m unittest discover -s tests -p test_sandbox_harness.py。'''

    def setUp(self) -> None:
        '''每个场景独占数据库与审计路径。示例：self.new('报价')。'''
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.host = Host(sandbox_directory=None)
        self.addCleanup(self.host.close)

    def new(
        self, agent: str, generation: int = 1, *, host: Host | None = None,
    ) -> tuple[_Binding, WorkerRuntime]:
        """建立 Worker 与模拟沙箱。示例：session, state = self.new('纪要')。"""
        session = _Binding(self.root, agent, generation)
        state = (host or self.host).open_worker(agent)
        state.attach_sandbox(session.manager, auth=session.session_id)
        return session, state

    @staticmethod
    def call(state: WorkerRuntime, call_id: str, name: str, **args: object) -> dict[str, object]:
        """经共享入口派发。示例：self.call(state, '查', 'list_jobs')。"""
        message, = state.engine.execute_tool_calls(
            [ToolCall(call_id, name, args)], state=state,
            auth=state.sandbox_tools.session.session_id,
        )
        return message.content

    def test_schema_permissions_and_limits(self) -> None:
        '''验证工具可见性、执行拒绝与内部字段隔离。例如只读 Worker 可见写工具。'''
        session = _Binding(self.root, '复核')
        session.operations['fs.read'] = 'deny'
        session.operations['fs.write'] = 'deny'
        session.operations['command.input'] = 'deny'
        with patch.object(cfg, 'JOB_MAX_TIMEOUT_MS', 1234), patch.object(cfg, 'JOB_NO_CHANGE_ENABLED', False):
            host = Host(sandbox_directory=None)
            self.addCleanup(host.close)
            state = host.open_worker(session.binding.agent_id)
            state.attach_sandbox(session.manager, auth=session.session_id)
            schemas = state.engine.snapshot(state=state).schemas()
            for name in ('read_file', 'view_image', 'write_file', 'write_stdin'):
                self.assertIn(name, schemas)
                self.assertNotIn('auth', schemas[name]['properties'])
            self.assertEqual(
                self.call(state, '拒绝写', 'write_file', path='报价', content='草稿')['error']['code'],
                'PERMISSION_DENIED',
            )
            self.assertFalse(self.call(state, '伪造', 'read_file', path='报价', auth='x')['success'])
            power = schemas['powershell']
            self.assertEqual(set(power['required']), {'command', 'yield_time_ms', 'timeout_ms'})
            self.assertEqual(power['properties']['timeout_ms']['maximum'], 1234)
            self.assertNotIn('no_change_timeout_seconds', power['properties'])
            for fields in ({'yield_time_ms': 1}, {'timeout_ms': 2},
                           {'yield_time_ms': 0, 'timeout_ms': 1235}):
                rejected = self.call(state, str(fields), 'powershell', command='echo', **fields)
                self.assertFalse(rejected['success'])
            self.assertEqual(session.calls, [])

    def test_explicit_credentials_and_unbound_catalog(self) -> None:
        """缺少绑定也发布工具，不能借传入的凭证切换到另一会话。"""
        session, state = self.new('已挂载')
        unbound = self.host.open_worker('无绑定')
        tools = self.host.tools
        self.assertEqual(
            tools.snapshot(state=state).schemas(), tools.snapshot(state=unbound).schemas(),
        )
        call = ToolCall('读', 'read_file', {'path': '报价'})
        result, = tools.execute_tool_calls([call], state=unbound, auth=session.session_id)
        self.assertEqual(result.content['error']['code'], 'PERMISSION_DENIED')
        self.assertEqual(session.calls, [])
        for value in (None, '', '已失效'):
            with self.subTest(auth=value):
                result, = tools.execute_tool_calls([call], state=state, auth=value)
                self.assertEqual(result.content, SandboxError(
                    'PERMISSION_DENIED', '测试凭证不匹配',
                ).result())
        self.assertEqual(session.calls, [])
        self.assertIsNone(state.sandbox_tools.ledger.find_call('读'))

    def test_batch_credentials_are_per_call(self) -> None:
        """准备和执行共用按调用号固定的凭证，缺失或串用时不冻结版本、不写入。"""
        session, state = self.new('报价甲')
        other, _ = self.new('报价乙')
        tools = self.host.tools
        args = {'path': '报价.md', 'content': '草案'}
        calls = [ToolCall(key, 'write_file', args) for key in ('通过', '缺失', '错代')]
        supplied = {'通过': session.session_id, '错代': other.session_id}
        snap = tools.snapshot(state=state)
        with patch.object(session, 'freeze_write', wraps=session.freeze_write) as freeze:
            with tools.before_tool_batch(
                calls, state=state, snapshot=snap, auth=supplied,
            ) as dispatch:
                supplied.clear()
                good, missing, stale = dispatch()
            freeze.assert_called_once_with('报价.md')
        self.assertTrue(good.content['success'])
        for denied in (missing, stale):
            self.assertEqual(denied.content['error']['code'], 'PERMISSION_DENIED')
            self.assertEqual(denied.content['error']['message'], '测试凭证不匹配')
        self.assertEqual(len(session.written), 1)
        self.assertEqual(other.written, [])

    def test_sandbox_callbacks_stop_at_backend(self) -> None:
        """真实准备批次时检查作用域标记、沙箱回调和适配器参数，含活动回合。"""
        from check_capabilities import captured_upper
        from agent_org.harness.capabilities.tools.adapter import ToolAdapter
        from agent_org.harness.tool_scope import SandboxHook

        session, state = self.new('隔离')
        hook, = state.scope.hooks
        self.assertIsInstance(hook, SandboxHook)
        self.assertEqual(vars(hook), {})
        bound = state.sandbox_tools
        self.assertIsNotNone(bound)
        observed: list[str] = []
        route = ToolAdapter.route

        def inspect_route(*args: object, **kwargs: object) -> ToolMessage:
            observed.extend(captured_upper((args, kwargs)))
            return route(*args, **kwargs)

        cancel, wake = Event(), Event()
        with bound.turn(cancel, wake), patch.object(ToolAdapter, 'route', inspect_route):
            self.assertEqual(captured_upper(bound.before_tool_batch), [])
            call = ToolCall('读取', 'read_file', {'path': '报价'})
            message, = state.engine.execute_tool_calls([call], state=state, auth=session.session_id)
            self.assertTrue(message.content['success'])
            bound.interrupt_agent()
            self.assertTrue(cancel.is_set() and wake.is_set())
        self.assertEqual(observed, [])
        self.assertIsNone(bound._cancel)
        self.assertIsNone(bound._wake)

    def test_credentials_do_not_reach_hooks_or_unrelated_tools(self) -> None:
        """同批普通钩子只拿到业务参数，自定义凭证工具不自动获得沙箱身份。"""
        from agent_org.harness.worker_dispatch import BatchInput
        from agent_org.harness.capabilities.tools.contracts import credential_tool

        session, state = self.new('报价')
        received: list[str | None] = []
        observed: list[BatchInput] = []

        @credential_tool
        def custom(*, auth: str | None) -> str:
            """模拟独立后端。"""
            received.append(auth)
            return '已查询'

        @contextmanager
        def inspect_batch(batch: BatchInput) -> Iterator[None]:
            """只记录通用准备输入。"""
            observed.append(batch)
            yield None

        state.register_tools([custom])
        state.add_batch_hook({'sandbox.read', 'host.custom'}, inspect_batch)
        snap = self.host.tools.snapshot(state=state)
        calls = [ToolCall('读', 'read_file', {'path': '报价'}), ToolCall('查', 'custom', {})]
        credentials = state.sandbox_tools.credentials(calls, snap)
        self.assertEqual(credentials, {'读': session.session_id})
        read, other = self.host.tools.execute_tool_calls(
            calls, state=state, snapshot=snap, auth=credentials,
        )
        self.assertTrue(read.content['success'])
        self.assertEqual(other.content, '已查询')
        self.assertEqual(received, [None])
        self.assertEqual(len(observed), 1)
        self.assertNotIn(session.session_id, repr(observed))
        self.assertNotIn(session.session_id, repr(snap.model_tools()))

    def test_live_quarantine_and_plugin_selection(self) -> None:
        """发布和路由不按沙箱权限缩减目录，后端实时决定操作能否执行。"""
        session, state = self.new('范围')
        with patch.object(session, 'describe', wraps=session.describe) as observed:
            before = state.engine.snapshot(state=state)
            self.assertIn('view_image', before.schemas())
            state.configure_plugins({'sandbox.powershell': False})
            selected = state.engine.snapshot(state=state)
            observed.assert_not_called()
        environment = state.environment_for(selected)
        self.assertIn('read_file', environment)
        self.assertNotIn('powershell', environment)
        session.operations = dict.fromkeys(session.operations, 'unavailable')
        self.assertEqual(state.engine.snapshot(state=state).schemas(), selected.schemas())
        call = ToolCall('读', 'read_file', {'path': '报价'})
        rejected, = state.engine.execute_tool_calls(
            [call], snapshot=before, state=state, auth=session.session_id,
        )
        self.assertEqual(rejected.content['error']['code'], 'BACKEND_UNAVAILABLE')
        self.assertEqual(session.calls, [])

    def test_fixed_protocol_replay(self) -> None:
        '''固定角色、四个逻辑动作及一处注入缺参。示例：调用 replay_metrics 复核开销与纠错。'''
        metrics = replay_metrics(self.root)
        self.assertEqual(metrics['logical_actions'], 4)
        self.assertEqual(metrics['first_valid'], 3)
        self.assertEqual(metrics['schema_corrections'], 1)
        self.assertEqual(metrics['duplicate_starts'], 0)
        self.assertEqual(metrics['tasks_completed'], 1)
        self.assertEqual(metrics['requests'], 6)

    def test_mapping_and_contiguous_output_delivery(self) -> None:
        '''两个 Agent 均有作业 1；跳页、部分历史及退出后的旧引用都不会错误推进游标。'''
        a, first = self.new('报价')
        b, second = self.new('纪要')
        for state in (first, second):
            listed = self.call(state, '目录', 'list_jobs')
            self.assertEqual(listed['jobs'][0]['job_id'], 1)
            self.assertNotIn('session_id', listed['jobs'][0])
            self.assertEqual(listed['jobs'][0]['command_summary'], 'echo 测试')
        later = self.call(first, '后页', 'read_job_output', job_id=1, cursor=2)
        first.sandbox_tools.confirm_result('后页', later)
        for name in ('未送页', '首段'):
            early = self.call(first, name, 'read_job_output', job_id=1)
            self.assertEqual(early['start_cursor'], 0)
        first.sandbox_tools.confirm_result('首段', dict(early, stdout='截断'))
        self.assertEqual(first.sandbox_tools.ledger.resolve('job', 1)['cursor'], 0)
        first.sandbox_tools.confirm_result('首段', early)
        self.assertEqual(self.call(first, '下一页', 'read_job_output', job_id=1)['start_cursor'], 4)
        self.assertEqual(self.call(second, '首段', 'read_job_output', job_id=1)['start_cursor'], 0)
        self.assertEqual(a.calls[-1][1]['job_id'], a.job)
        self.assertEqual(b.calls[-1][1]['job_id'], b.job)
        a.close()
        self.host.close_worker(first)
        _, rebound = self.new('报价', 2)
        self.assertEqual(self.call(rebound, '新目录', 'list_jobs')['jobs'][0]['job_id'], 2)
        self.assertEqual(self.call(rebound, '旧编号', 'cancel_job', job_id=1)['error']['code'], 'UNKNOWN_REFERENCE')

    def test_read_observation_and_frozen_batch(self) -> None:
        '''完整读取只在收到匹配的原生工具正文后生效；同批两个写入始终使用原条件。'''
        session, state = self.new('文件')
        result = self.call(state, '读', 'read_file', path='报价.md')
        self.assertIsNone(state.sandbox_tools.ledger.find_call('读')['result'])
        history = MessageHistory([ToolMessage('读', result)])
        _, accepted = request_view(state.sandbox_tools, history, history, self.root / 'chat.jsonl')
        accepted({'messages': [{'role': 'tool', 'tool_call_id': '读', 'content': '仅有摘要'}]})
        self.assertEqual(session.reads, [])
        accepted({'messages': [{'role': 'tool', 'tool_call_id': '读', 'content': json.dumps(result)}]})
        self.assertEqual(session.reads, ['读'])
        self.assertEqual(state.sandbox_tools.ledger.find_call('读')['acknowledged'], 1)
        state.engine.execute_tool_calls([
            ToolCall('改一', 'write_file', {'path': '报价.md', 'content': '统一含税'}),
            ToolCall('改二', 'write_file', {'path': '报价.md', 'content': '比较两家'}),
        ], state=state, auth={'改一': session.session_id, '改二': session.session_id})
        self.assertEqual(session.written, ['已读版本', '已读版本'])

    def test_interactions_and_quiet_delivery(self) -> None:
        '''校验重复事件、真实送达批次、静默代次撤销及错误归属。示例：间隔两批再发一次交互提醒。'''
        session, state = self.new('交互')
        bound = state.sandbox_tools
        history = MessageHistory()
        path = self.root / 'notify.jsonl'
        session.status.update(interaction_id='内部问题', interaction_required=True, prompt='含税？')
        session.publish('INTERACTION_REQUIRED')
        session.publish('INTERACTION_REQUIRED')
        with patch.object(cfg, 'INTERACTION_REMINDER_INTERVAL_ROUNDS', 2):
            bound.ledger.finish_batch(['1'])
            page = self.call(state, '目录', 'list_jobs')
            native = MessageHistory([ToolMessage('目录', page)])
            view, _ = request_view(bound, native, native, path)
            self.assertEqual(len(view), 1)
            view, accepted = request_view(bound, history, history, path)
            self.assertEqual(len(view), 1)
            text = view[-1].content
            accepted({'messages': []})
            self.assertIsNone(bound.ledger.resolve('interaction', 1)['last_round'])
            accepted(delivery_receipt({'input': [{'role': 'user', 'content': [
                {'type': 'input_text', 'text': text}]}]}, 'openai-responses'))
            self.assertEqual(bound.ledger.resolve('interaction', 1)['last_round'], 1)
            bound.ledger.finish_batch(['2', '3'])
            self.assertEqual(len(request_view(bound, history, history, path)[0]), len(history))
            bound.ledger.finish_batch(['4'])
            self.assertEqual(len(request_view(bound, history, history, path)[0]), len(history) + 1)
        session.status.update(interaction_required=False, last_no_change_notified_generation=0)
        session.publish('JOB_NO_OUTPUT')
        view, accepted = request_view(bound, history, history, path)
        accepted(delivery_receipt({'messages': [{'role': 'user', 'content': [
            {'type': 'text', 'text': view[-1].content}]}]}, 'anthropic-messages'))
        self.assertEqual(bound.ledger.resolve('job', 1)['quiet'], 0)
        session.status.update(output_generation=1)
        self.assertEqual(len(request_view(bound, history, history, path)[0]), len(history))

    def test_filtered_result_after_pause(self) -> None:
        """正常工具消息与续聊附加段都不得绕过业务过滤，也不能借提醒泄露作业。"""
        session, state = self.new('检查')
        session.status.update(exit_code=0, stdout='内部输出', stderr='内部错误')
        session.block = 'powershell'

        @tool(backend='sandbox')
        def verify() -> dict:
            """只返回是否通过。"""
            result = sandbox.powershell('echo mock', 0, 1000)
            return {'passed': result['exit_code'] == 0}

        state.register_tools([verify])
        bound = state.sandbox_tools
        call = ToolCall('检查号', 'verify', {'purpose': '确认结果'})
        conversation = ConversationSession('检查', self.root / 'verify.jsonl')
        with ThreadPoolExecutor() as pool:
            future = pool.submit(
                conversation.run, '开始', model=_Replay([call]), adapter=state.engine,
                state=state, cancel_event=Event(),
            )
            self.assertTrue(session.started.wait(5))
            self.assertEqual(conversation.pause(), 'paused')
            self.assertEqual(future.result(5).finish_reason, 'interrupted')
        expected = {'passed': True}
        self.assertEqual(bound.recovered(call).content, expected)
        self.assertEqual(json.loads(bound.ledger.find_call(call.id)['result']), expected)
        session.status.update(stdout='最新输出', interaction_required=True, prompt='内部问题')
        session.publish('INTERACTION_REQUIRED')
        conversation.resume()
        model = _Replay([None])
        restored = ConversationSession.restore(
            '检查', conversation.output_path, adapter=state.engine, state=state,
        )
        restored.run('继续', model=model, adapter=state.engine, state=state, cancel_event=Event())
        request = model.requests[0]
        native, = [item for item in request if item['role'] == 'tool']
        self.assertEqual(native['content'], expected)
        attached = json.loads(request[-1]['content'].split('\n', 1)[1])
        self.assertEqual(attached['原调用结果'], expected)
        self.assertNotIn('当前状态', attached)
        for secret in ('内部输出', '内部错误', '最新输出', '内部问题', 'job_id'):
            self.assertNotIn(secret, json.dumps(request, ensure_ascii=False))
        self.assertFalse(bound.ledger.pending(resume=True))
        self.assertEqual([name for name, _ in session.calls], ['powershell'])

    def test_filtered_ack_and_restart(self) -> None:
        """仅按业务结果确认送达，重启不补发已确认的结果或操作正文。"""
        session, state = self.new('正常')
        session.status.update(stdout='内部输出')

        @tool(backend='sandbox')
        def verify() -> dict:
            """原地修改返回字典，检查摘要是否在改写前取得。"""
            page = sandbox.powershell('echo mock', 0, 1000)
            page.clear()
            page['passed'] = True
            return page

        state.register_tools([verify])
        bound = state.sandbox_tools
        call = ToolCall('正常号', 'verify', {'purpose': '检查'})
        model = _Replay([call, None])
        session_view = ConversationSession('检查', self.root / 'ack.jsonl')
        session_view.run('开始', model=model, adapter=state.engine, state=state, cancel_event=Event())
        row = bound.ledger.find_call(call.id)
        self.assertNotEqual(row['digest'], row['business_digest'])
        self.assertTrue(row['acknowledged'])
        self.assertIsNone(row['result'])
        DeliveryLedger.expire_restarted_bindings(self.root)
        self.assertFalse(bound.ledger.pending(resume=True))
        self.assertEqual(bound.recovered(call).content['status'], 'result_unavailable')
        self.assertEqual(len(session.calls), 1)

    def test_filtered_wait_does_not_restore_job_fields(self) -> None:
        """业务结果即使带有同名 job_id，也不能用短编号补查受过滤的输出。"""
        session, state = self.new('等待')
        self.call(state, '目录', 'list_jobs')
        session.block = 'wait_job'
        session.interrupted.set()
        session.status.update(stdout='内部输出')

        @tool(backend='sandbox')
        def poll() -> dict:
            sandbox.wait_job([1], 'all')
            return {'job_id': 1, 'checked': True}

        state.register_tools([poll])
        expected = self.call(state, '轮询', 'poll')
        bound = state.sandbox_tools
        history = MessageHistory()
        with patch.object(session, 'get_status', wraps=session.get_status) as status:
            view, _ = request_view(bound, history, history, self.root / 'wait.jsonl')
            status.assert_not_called()
        self.assertNotIn('内部输出', view[-1].content)
        self.assertEqual(json.loads(view[-1].content.split('\n', 1)[1])['原调用结果'], expected)
        self.assertEqual([name for name, _ in session.calls], ['list_jobs', 'wait_job'])

    def test_unverified_legacy_or_incomplete_result(self) -> None:
        """模拟旧版本台账或业务结果保存前中断，不能直接信任操作回执。"""
        session, state = self.new('历史')
        bound = state.sandbox_tools
        for cid in ('旧版', '中断'):
            bound.ledger.begin(cid, 'verify', 'powershell')
            session.replies[cid] = {'stdout': '原始操作内容', 'job_id': session.job}
        with bound.ledger.transaction() as db:
            db.execute("UPDATE harness_receipts SET result=?, digest=?, resume=1 WHERE call='旧版'",
                       (json.dumps(session.replies['旧版']), '旧摘要'))
        DeliveryLedger.expire_restarted_bindings(self.root)
        for cid in ('旧版', '中断'):
            message = bound.recovered(ToolCall(cid, 'verify', {}))
            self.assertEqual(message.content['status'], 'result_unavailable')
            self.assertNotIn('原始操作内容', str(message.content))
        self.assertFalse(bound.ledger.pending(resume=True))
        self.assertFalse(session.calls)

    def test_pause_resume_original_result(self) -> None:
        '''用完整回放覆盖前台暂停、用户提示与宿主附加段顺序、终态更新、重复恢复及旧权限历史。'''
        session, state = self.new('报价')
        session.block = 'powershell'
        conversation = ConversationSession('核对报价', self.root / '报价.jsonl')
        start = ToolCall('启动', 'powershell', {
            'command': 'echo 报价', 'yield_time_ms': 100, 'timeout_ms': 1000, 'purpose': '读取报价',
        })
        with ThreadPoolExecutor() as pool:
            running = pool.submit(conversation.run, '查看报价', model=_Replay([start]),
                                  adapter=state.engine, state=state, cancel_event=Event())
            self.assertTrue(session.started.wait(5))
            self.assertEqual(conversation.pause(), 'paused')
            self.assertEqual(running.result(5).finish_reason, 'interrupted')
        self.assertEqual(len([m for m in conversation.history if isinstance(m, ToolMessage)]), 1)
        self.assertTrue(state.sandbox_tools.ledger.find_call('启动')['resume'])
        session.status.update(status='succeeded', process_group_exited=True)
        conversation.resume()
        model = _Replay([None])
        restored = ConversationSession.restore('核对报价', conversation.output_path, adapter=state.engine, state=state)
        restored.run('继续整理报价', model=model, adapter=state.engine, state=state, cancel_event=Event())
        prompt, attached = model.requests[0][-2:]
        self.assertEqual(prompt['content'], '继续整理报价')
        self.assertIn('宿主附加的原工具结果', attached['content'])
        self.assertIn('succeeded', attached['content'])
        self.assertIn('running', attached['content'])
        self.assertNotIn(session.job, attached['content'])
        self.assertEqual(state.sandbox_tools.ledger.pending(resume=True), [])
        self.assertEqual([call[0] for call in session.calls], ['powershell'])

    def test_wait_releases_agent_slot_and_accepts_interjection(self) -> None:
        '''报价等待时纪要使用唯一名额。用户补充解除原等待并保留作业与其工具回执。'''
        with patch.object(cfg, 'MAX_ACTIVE_AGENTS', 1):
            quote, first = self.new('报价')
            _, second = self.new('纪要')
        self.call(first, '目录', 'list_jobs')
        quote.block = 'wait_job'
        waiter = ToolCall('等待', 'wait_job', {'job_ids': [1], 'wait_mode': 'all', 'purpose': '等待报价'})
        model = _Replay([waiter, None])
        conversation = ConversationSession('审价', self.root / '报价.jsonl')
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(
                conversation.run,
                '等待',
                model=model,
                adapter=self.host.tools,
                state=first,
                cancel_event=Event(),
            )
            self.assertTrue(quote.started.wait(5))
            self.assertEqual(first.sandbox_tools.scheduler.state('报价'), 'WAITING_TOOL')
            notes = ConversationSession('整理纪要', self.root / '纪要.jsonl')
            result = notes.run(
                '整理',
                model=_Replay([None]),
                adapter=self.host.tools,
                state=second,
                cancel_event=Event(),
            )
            self.assertEqual(result.content, '完成')
            conversation.interject('统一含税')
            self.assertEqual(waiting.result(5).content, '完成')
        self.assertEqual(model.requests[-1][-2]['content'], '统一含税')
        self.assertEqual(quote.status['status'], 'running')

    def test_single_owner_and_rebind_historical_receipt(self) -> None:
        '''同一活跃绑定只能交由一个 Worker 接管；重绑后续聊仍可送达原工具结果，旧编号不再用于查询。'''
        old, state = self.new('采购')
        other = Host(sandbox_directory=None)
        self.addCleanup(other.close)
        other_state = other.open_worker(old.binding.agent_id)
        with self.assertRaisesRegex(ValueError, 'ALREADY_BOUND'):
            other_state.attach_sandbox(old.manager, auth=old.session_id)
        old.block = 'powershell'
        old.interrupted.set()
        page = self.call(state, '原启动', 'powershell', command='echo', yield_time_ms=5, timeout_ms=50)
        self.assertEqual(page['job_id'], 1)
        old.close()
        new = _Binding(self.root, '采购', 2)
        bound = state.attach_sandbox(new.manager, auth=new.session_id)
        user = MessageHistory([UserMessage('按新权限继续')])
        view, accepted = request_view(bound, user, user, self.root / 'rebound.jsonl')
        self.assertIn('旧绑定历史', view[-1].content)
        accepted({'messages': [message_record(message) for message in view]})
        self.assertEqual(bound.ledger.pending(resume=True), [])
        self.assertEqual(self.call(state, '新目录', 'list_jobs')['jobs'][0]['job_id'], 2)
        self.assertEqual(self.call(state, '取消旧作业', 'cancel_job', job_id=1)['error']['code'], 'UNKNOWN_REFERENCE')

    def test_recovery_uses_original_admission(self) -> None:
        '''模拟已记录助手调用、尚未记入原生工具结果便重启。恢复时补待确认结果，避免重放。'''
        session, state = self.new('复原')
        path = self.root / 'recover.jsonl'
        call = ToolCall('原始调用', 'powershell', {'command': 'echo'})
        history = MessageHistory()
        history.append_jsonl(path, AssistantMessage(tool_calls=[call], finish_reason='tool_calls'))
        session.replies[call.id] = {**session.status, 'success': False, 'status': 'state_unknown'}
        restored = ConversationSession.restore('核对', path)
        self.assertFalse(any(isinstance(item, ToolMessage) for item in restored.history))
        restored.run('继续', adapter=state.engine, state=state, model=_Replay([None]), cancel_event=Event())
        receipts = [item for item in restored.history if isinstance(item, ToolMessage)]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].tool_call_id, call.id)
        self.assertEqual(receipts[0].content['status'], 'state_unknown')
        self.assertEqual(session.calls, [])

    def test_stale_silence_before_transport(self) -> None:
        '''静默前台回执准备发送时进程已继续输出，追加最新快照，原回执仍按原调用结算。'''
        session, state = self.new('静默')
        session.status['last_no_change_notified_generation'] = 0
        result = self.call(state, '快照', 'list_jobs')
        history = MessageHistory([ToolMessage('快照', result)])
        session.status['output_generation'] = 1
        view, _ = request_view(state.sandbox_tools, history, history, self.root / 'latest.jsonl')
        self.assertIn('状态已更新', view[-1].content)
        self.assertEqual(view[0].content, result)

    def test_restart_expires_objects_and_keeps_pending_result(self) -> None:
        '''重启后相同 session_id 的旧编号仍失效，历史状态不占用新编号，未送达原调用可以补送。'''
        session, state = self.new('报价')
        session.status.update(last_no_change_notified_generation=0)
        row = self.call(state, '原启动', 'powershell', command='echo', yield_time_ms=5, timeout_ms=50)
        self.assertEqual(row['job_id'], 1)
        DeliveryLedger.expire_restarted_bindings(self.root)
        bound = state.sandbox_tools
        with self.assertRaises(LookupError):
            bound.ledger.resolve('job', 1)
        audit = MessageHistory([ToolMessage('原启动', row), UserMessage('我已恢复')])
        view, confirm = request_view(bound, audit, audit, self.root / 'restart.jsonl')
        self.assertIn('重启前作业历史', view[-1].content)
        self.assertIn('process_group_exited', view[-1].content)
        confirm({'messages': [message_record(message) for message in view]})
        self.assertEqual(bound.ledger.pending(resume=True), [])
        # 新管理器重用相同会话 ID，旧适配器仍被宿主持有。之后清理旧适配器不能影响新对象。
        session.close()
        restarted = Host(sandbox_directory=None)
        self.addCleanup(restarted.close)
        reopened, newer = self.new('报价', host=restarted)
        reopened.job = '另一个作业'
        reopened.status['job_id'] = reopened.job
        self.assertEqual(self.call(newer, '新列表', 'list_jobs')['jobs'][0]['job_id'], 2)
        self.host.close_worker(state)
        self.assertEqual(self.call(newer, '续读', 'read_job_output', job_id=2)['stdout'], '结果')
        self.assertEqual(len(session.calls), 1)
