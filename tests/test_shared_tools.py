'''以隔离回合、并发屏障和模拟后端验收共享适配器。运行 unittest discover -s tests。'''
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from types import SimpleNamespace
from unittest import TestCase

from agent_org.host import Host
from agent_org.harness.context.messages import ToolCall
from agent_org.harness.model.protocol_model import ProtocolModel
from agent_org.harness.session import ConversationSession, SessionStateError
from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.runtime import WorkerRuntime
from agent_org.harness.capabilities.tools.batch import BatchInput
from agent_org.harness.capabilities.tools.contracts import SkillSpec
from test_sandbox_harness import _Binding
from test_skill_delivery import SkillReplay


def echo(value: str) -> str:
    '''回显业务值，例如 echo('报价') 返回“报价”。'''
    return value


class SharedToolsTest(TestCase):
    '''每项用例使用一个公共引擎和独立的报价、纪要状态。'''

    def setUp(self) -> None:
        '''创建临时目录和宿主，模拟两个独立派工编号。'''
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.host = Host(sandbox_directory=None)
        self.addCleanup(self.host.close)
        self.quote = self.host.open_worker('报价-1')
        self.notes = self.host.open_worker('纪要-1')

    def test_host_requires_worker_scope(self) -> None:
        '''宿主只接受作用域明确的调用。例如遗漏 state 时，即使已有 Worker 也不能派发。'''
        with self.assertRaises(TypeError):
            ToolAdapter(shared=False)
        self.assertFalse(hasattr(ToolAdapter, 'from_functions'))
        self.assertFalse(hasattr(self.quote, 'bind_sandbox'))
        with self.assertRaises(AttributeError):
            self.host.tools.context_directory = self.root
        with self.assertRaises(TypeError):
            self.host.tools.snapshot()
        with self.assertRaises(TypeError):
            self.host.tools.execute_tool_calls([])
        journal = self.root / '未绑定.jsonl'
        with self.assertRaisesRegex(ValueError, 'WORKER_SCOPE_MISMATCH'):
            ConversationSession('报价', journal).run(
                '开始', model=SkillReplay([None]), adapter=self.host.tools, cancel_event=Event(),
            )
        self.assertFalse(journal.exists())
        self.assertFalse(journal.with_suffix('.checkpoint.json').exists())

    def test_catalog_visibility_revisions_and_restart(self) -> None:
        '''核对共享定义、不同步骤的模型请求、同名注册撤销和恢复时的 Worker 身份。'''
        third = self.host.open_worker('报价-2')
        snapshots = [self.host.tools.snapshot(state=w) for w in (self.quote, self.notes, third)]
        self.assertIs(snapshots[0].functions[0], snapshots[1].functions[0])
        self.assertIs(snapshots[0].functions[0], snapshots[2].functions[0])
        self.assertIs(self.quote.engine, third.engine)
        self.assertIn('write_file', snapshots[0].schemas())
        self.assertNotIn('state', snapshots[0].schemas()['skill']['properties'])
        with self.assertRaisesRegex(ValueError, 'TOOL_SNAPSHOT_OWNER'):
            self.host.tools.execute_tool_calls([], state=self.notes, snapshot=snapshots[0])
        with self.assertRaisesRegex(ValueError, 'Duplicate tool name'):
            self.quote.register_tools([snapshots[0].functions[0]])
        def invalid(auth: str) -> str:
            '''模拟无意公开内部字段的插件。'''
            return auth

        with self.assertRaisesRegex(ValueError, 'RUNTIME_FIELD_COLLISION'):
            self.quote.register_tools([invalid])
        remove = self.quote.register_tools([echo])
        call = ToolCall('同一编号', 'echo', {'value': '含税'})
        original = self.host.tools.snapshot(state=self.quote)
        result, = self.host.tools.execute_tool_calls([call], state=self.quote)
        self.assertEqual(result.content, '含税')
        self.assertNotIn('echo', self.host.tools.snapshot(state=self.notes).schemas())
        self.quote.configure_tools({'echo': False})
        self.quote.configure_tools({'echo': True})
        rejected, = self.host.tools.execute_tool_calls([call], state=self.quote, snapshot=original)
        self.assertFalse(rejected.content['success'])
        original = self.host.tools.snapshot(state=self.quote)
        remove()
        self.quote.register_tools([echo])
        rejected, = self.host.tools.execute_tool_calls([call], state=self.quote, snapshot=original)
        self.assertFalse(rejected.content['success'])

        skill = SkillSpec('tax', '报价口径', '仅本报价使用含税价。')
        self.quote.register_skills([skill])
        path = self.root / 'quote.jsonl'
        session = ConversationSession('报价', path)
        read = ToolCall('读流程', 'skill', {'name': 'tax'})
        model = SkillReplay([read, None], strict=True)
        session.run(
            '核对报价', model=model, adapter=self.host.tools, state=self.quote, cancel_event=Event(),
            select_tools=lambda step: ['skill'] if step == 1 else ['echo'],
        )
        self.assertEqual([set(row) for row in model.schemas], [{'skill'}, {'echo'}])
        self.assertEqual(self.quote.active_skill_ids, {'tax'})
        self.assertFalse(self.notes.active_skill_ids)
        with self.assertRaises(SessionStateError):
            ConversationSession.restore('报价', path, adapter=self.host.tools, state=self.notes)
        self.host.close_worker(self.quote)
        with self.assertRaisesRegex(ValueError, 'WORKER_SCOPE'):
            self.host.tools.snapshot(state=self.quote)
        self.assertIn('skill', self.host.tools.snapshot(state=self.notes).schemas())
        self.host.close()
        self.host.close()
        restarted = Host(sandbox_directory=None)
        self.addCleanup(restarted.close)
        scope = restarted.open_worker('报价-1')
        scope.register_skills([skill])
        restored = ConversationSession.restore('报价', path, adapter=restarted.tools, state=scope)
        restored.run('继续', model=SkillReplay([None]), adapter=restarted.tools, cancel_event=Event())
        self.assertEqual(scope.active_skill_ids, {'tax'})

    def test_busy_worker_cannot_replace_checkpoint(self) -> None:
        """另一个会话对象在同一记录上未获准入时，保留原回合的历史和检查点。"""
        journal = self.root / 'owned.jsonl'
        session = ConversationSession('报价', journal)
        session.run('已确认含税', model=SkillReplay([None]), adapter=self.host.tools,
                    state=self.quote, cancel_event=Event())
        checkpoint = journal.with_suffix('.checkpoint.json')
        previous = (journal.read_bytes(), checkpoint.read_bytes())
        with self.quote.turn(lambda: None):
            duplicate = ConversationSession('报价', journal)
            with self.assertRaisesRegex(RuntimeError, 'WORKER_TURN_UNAVAILABLE'):
                duplicate.run('并发回合', model=SkillReplay([None]), adapter=self.host.tools,
                              state=self.quote, cancel_event=Event())
        self.assertEqual(previous, (journal.read_bytes(), checkpoint.read_bytes()))

    def test_hook_order_failure_and_late_revocation(self) -> None:
        '''验证处理器次序、非法参数排除、资源清理和准备期间撤权。'''
        events: list[str] = []
        entered = Event()
        release = Event()

        def send(value: str) -> str:
            '''记录模拟发送次数，例如 send('草案')。'''
            events.append('执行')
            return value

        @contextmanager
        def first(batch: BatchInput) -> Iterator[None]:
            '''记录首个处理器且验证输入只含预校验通过的调用。'''
            self.assertEqual([call.id for call in batch.calls], ['合法'])
            self.assertEqual(batch.worker_id, self.quote.worker_id)
            events.append('准备一')
            try:
                yield None
            finally:
                events.append('清理一')

        @contextmanager
        def second(batch: BatchInput) -> Iterator[None]:
            '''用事件控制第二个准备操作，便于交错另一会话。'''
            events.append('准备二')
            entered.set()
            self.assertTrue(release.wait(5))
            try:
                yield None
            finally:
                events.append('清理二')

        self.quote.register_tools([send, echo])
        self.notes.register_tools([echo])
        self.quote.add_batch_hook({'host.send'}, first)
        remove = self.quote.add_batch_hook({'host.send'}, second)
        calls = [ToolCall('合法', 'send', {'value': '草案'}), ToolCall('非法', 'send', {})]
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(self.host.tools.execute_tool_calls, calls, state=self.quote)
            try:
                self.assertTrue(entered.wait(5))
                unrelated = ToolCall('合法', 'echo', {'value': '纪要'})
                result, = self.host.tools.execute_tool_calls([unrelated], state=self.notes)
                self.assertEqual(result.content, '纪要')
                self.quote.configure_tools({'send': False})
            finally:
                release.set()
            self.assertTrue(all(not result.content['success'] for result in pending.result(timeout=5)))
        self.assertEqual(events, ['准备一', '准备二', '清理二', '清理一'])
        self.quote.configure_tools({'send': True})
        events.clear()
        result, invalid = self.host.tools.execute_tool_calls(calls, state=self.quote)
        self.assertEqual(result.content, '草案')
        self.assertFalse(invalid.content['success'])
        self.assertEqual(events, ['准备一', '准备二', '执行', '清理二', '清理一'])
        remove()

        @contextmanager
        def fail(batch: BatchInput) -> Iterator[None]:
            '''注入准备错误，依赖该准备的调用必须保持未执行。'''
            if batch.calls:
                raise OSError('模拟准备失败')
            yield None

        self.quote.add_batch_hook({'host.send'}, fail)
        events.clear()
        rejected, good = self.host.tools.execute_tool_calls(
            [calls[0], ToolCall('独立调用', 'echo', {'value': '纪要'})], state=self.quote,
        )
        self.assertEqual(rejected.content['error']['code'], 'BATCH_PREPARATION_FAILED')
        self.assertEqual(good.content, '纪要')
        self.assertEqual(events, ['准备一', '清理一'])
        self.assertEqual(self.host.tools.execute_tool_calls([], state=self.quote), [])

    def test_shared_sandbox_interleaving(self) -> None:
        '''两个绑定使用相同调用号和作业编号，并发写入时仍逐次使用本代凭证。'''
        sessions = [_Binding(self.root, w.worker_id) for w in (self.quote, self.notes)]
        manager = SimpleNamespace(session={s.session_id: s for s in sessions}.__getitem__)
        with self.assertRaisesRegex(ValueError, 'SANDBOX_WORKER'):
            self.quote.attach_sandbox(manager, auth=sessions[1].session_id)
        for worker, session in zip((self.quote, self.notes), sessions):
            worker.attach_sandbox(manager, auth=session.session_id)
        sessions[0].operations['fs.write'] = 'deny'
        barrier = Barrier(2)

        def run(worker: WorkerRuntime) -> tuple[dict, dict, dict]:
            '''让两个 Worker 在相同模型调用号下启动互不相关的批次。'''
            snap = self.host.tools.snapshot(state=worker)
            barrier.wait(timeout=5)
            calls = [
                ToolCall('保存', 'write_file', {'path': '草案.md', 'content': worker.worker_id}),
                ToolCall('列表', 'list_jobs', {}),
                ToolCall('伪造', 'read_file', {'path': '草案.md', 'auth': '模型输入'}),
            ]
            write, jobs, invalid = self.host.tools.execute_tool_calls(
                calls, state=worker, snapshot=snap,
                auth=worker.sandbox_tools.credentials(calls, snap),
            )
            return write.content, jobs.content, invalid.content

        with ThreadPoolExecutor() as pool:
            a, b = list(pool.map(run, (self.quote, self.notes)))
        self.assertEqual(a[0]['error']['code'], 'PERMISSION_DENIED')
        self.assertTrue(b[0]['success'])
        self.assertEqual(a[1]['jobs'][0]['job_id'], b[1]['jobs'][0]['job_id'])
        self.assertFalse(a[2]['success'])
        self.assertFalse(b[2]['success'])
        self.assertFalse(sessions[0].written)
        self.host.close_worker(self.quote)
        self.assertFalse(sessions[0].closed)
        self.assertIn('read_file', self.host.tools.snapshot(state=self.notes).schemas())

    def test_cancel_during_sandbox_preparation_and_rebind(self) -> None:
        '''准备后撤销本代或取消回合，确认依赖调用零执行且相邻 Worker 继续运行。'''
        original = _Binding(self.root, self.quote.worker_id)
        replacement = _Binding(self.root, self.quote.worker_id, generation=2)
        manager = SimpleNamespace(session={
            original.session_id: original, replacement.session_id: replacement,
        }.__getitem__)
        self.quote.attach_sandbox(manager, auth=original.session_id)
        self.quote.register_tools([echo])
        call = ToolCall('写', 'write_file', {'path': '报价', 'content': '含税'})
        stop = Event()
        snap = self.host.tools.snapshot(state=self.quote)
        with self.host.tools.before_tool_batch(
            [call], state=self.quote, snapshot=snap, cancelled=stop.is_set,
            auth=original.session_id,
        ) as dispatch:
            stop.set()
            cancelled, = dispatch()
            self.assertEqual(cancelled.content['error']['code'], 'TASK_CANCELLED')
        with self.assertRaisesRegex(RuntimeError, 'ALREADY_SETTLED'):
            dispatch()
        self.notes.register_tools([echo])
        local = ToolCall('同批普通项', 'echo', {'value': '继续执行'})
        with self.host.tools.before_tool_batch(
            [call, local], state=self.quote, snapshot=snap, auth={call.id: original.session_id},
        ) as dispatch:
            original.close()
            self.quote.attach_sandbox(manager, auth=replacement.session_id)
            rejected, independent = dispatch()
            self.assertEqual(rejected.content['error']['code'], 'TOOL_REVOKED')
            self.assertEqual(independent.content, '继续执行')
            other, = self.host.tools.execute_tool_calls(
                [ToolCall('写', 'echo', {'value': '纪要'})], state=self.notes,
            )
            self.assertEqual(other.content, '纪要')
        self.assertFalse(original.written)
        self.assertFalse(replacement.written)
        accepted, = self.host.tools.execute_tool_calls(
            [call], state=self.quote, auth=replacement.session_id,
        )
        self.assertTrue(accepted.content['success'])

    def test_three_protocols(self) -> None:
        '''逐协议核对实际发布字段、解析模型调用，并按原编号生成下一次模型请求。'''
        self.quote.register_tools([echo])
        snap = self.host.tools.snapshot(state=self.quote, selection=['echo'])
        args = {'value': '含税'}
        encoded = json.dumps(args, ensure_ascii=False)
        responses = {
            'openai-completions': {'choices': [{'finish_reason': 'tool_calls', 'message': {
                'tool_calls': [{'id': 'cid', 'type': 'function', 'function': {
                    'name': 'echo', 'arguments': encoded,
                }}],
            }}]},
            'openai-responses': {'status': 'completed', 'output': [{
                'type': 'function_call', 'call_id': 'cid', 'name': 'echo', 'arguments': encoded,
            }]},
            'anthropic-messages': {'stop_reason': 'tool_use', 'content': [{
                'type': 'tool_use', 'id': 'cid', 'name': 'echo', 'input': args,
            }]},
        }
        for protocol, response in responses.items():
            with self.subTest(protocol=protocol):
                model = ProtocolModel(
                    'fixture', '固定模型', protocol=protocol, base_url='https://fixture.invalid/v1',
                )
                self.addCleanup(model.client.close)
                model.bind_snapshot(snap.model_tools())
                first = model.prepare([], model.codec(), stream=False)
                self.assertEqual(len(first['tools']), 1)
                tool = first['tools'][0].get('function', first['tools'][0])
                self.assertEqual(tool['name'], 'echo')
                schema = tool.get('parameters', tool.get('input_schema'))
                self.assertEqual(set(schema['properties']), {'value'})
                reply = model.codec().parse(response)
                result, = self.host.tools.execute_tool_calls(
                    reply.tool_calls, state=self.quote, snapshot=snap,
                )
                self.assertEqual(result.tool_call_id, 'cid')
                self.assertEqual(result.content, '含税')
                body = model.prepare([reply, result], model.codec(), stream=False)
                history = body.get('messages', body.get('input'))
                self.assertIn('cid', json.dumps(history[-1], ensure_ascii=False))
                self.assertIn('含税', json.dumps(history[-1], ensure_ascii=False))

    def test_close_drains_only_admitted_worker(self) -> None:
        '''工具已准入时撤权，排队的新调用被拒绝；关闭该 Worker 等在途结果安全结算。'''
        entered, release, closing = Event(), Event(), Event()

        def hold() -> str:
            '''等待模拟后端回执，例如由测试宿主设置 release 后返回。'''
            entered.set()
            if not release.wait(5):
                raise TimeoutError('测试屏障未释放')
            return '已结算'

        self.quote.register_tools([hold])
        self.quote.add_cleanup(lambda: None, interrupt=closing.set)
        self.notes.register_tools([echo])
        call = ToolCall('报价调用', 'hold', {})
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(self.host.tools.execute_tool_calls, [call], state=self.quote)
            try:
                self.assertTrue(entered.wait(5))
                self.quote.configure_tools({'hold': False})
                denied, = self.host.tools.execute_tool_calls([call], state=self.quote)
                self.assertFalse(denied.content['success'])
                drained = pool.submit(self.host.close_worker, self.quote)
                self.assertTrue(closing.wait(5))
                self.assertFalse(drained.done())
                other, = self.host.tools.execute_tool_calls(
                    [ToolCall('纪要调用', 'echo', {'value': '完成'})], state=self.notes,
                )
                self.assertEqual(other.content, '完成')
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5)[0].content, '已结算')
            drained.result(timeout=5)

    def test_cleanup_keeps_original_result(self) -> None:
        '''执行后清理出错时保留成功回执，宿主显式报告该 Worker 收尾待核实。'''
        host = Host(sandbox_directory=None, functions=[echo])
        worker = host.open_worker('清理测试')

        @contextmanager
        def broken_cleanup(batch: BatchInput) -> Iterator[None]:
            '''在已派发工具返回以后模拟资源清理错误。'''
            try:
                yield None
            finally:
                raise OSError('模拟资源未释放')

        worker.add_batch_hook({'host.echo'}, broken_cleanup)
        call = ToolCall('原调用', 'echo', {'value': '已完成'})
        result, = host.tools.execute_tool_calls([call], state=worker)
        self.assertEqual((result.tool_call_id, result.content), ('原调用', '已完成'))
        self.assertTrue(worker.closed)
        with self.assertRaisesRegex(RuntimeError, 'CLEANUP_UNCONFIRMED'):
            host.close()
