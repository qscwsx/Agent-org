"""验证工具声明、实际沙箱操作、调用隔离和旧回执兼容。"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import Context, copy_context
from functools import wraps
import inspect
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from typing import TYPE_CHECKING, Annotated
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from agent_org.host import Host
from agent_org.harness import configuration as cfg
from agent_org.harness.capabilities.tools import ToolSpec, tool
from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.capabilities.tools.builtin import sandbox_definitions
from agent_org.harness.capabilities.tools.builtin.common.view_image import bind_view_image
from agent_org.harness.capabilities.tools.contracts import credential_tool
from agent_org.harness.capabilities.tools.extensions import CallContext, InputExtension
from agent_org.harness.capabilities.tools.presentation import PurposeExtension
from agent_org.harness.context.messages import ToolCall, ToolMessage
from agent_org.harness.model.protocol_model import ProtocolModel
from agent_org.harness.session import ConversationSession
from agent_org.harness.sandbox_delivery import DeliveryLedger
from agent_org.harness.sandbox_tools import sandbox_binding
from agent_org.sandbox import operations as sandbox
from agent_org.sandbox.storage import connect
from test_sandbox_harness import _Binding, _Replay

if TYPE_CHECKING:
    from typing import Any as TypeCheckingOnly


@tool(backend="sandbox")
def read_document(path: str, offset: int = 0) -> dict:
    """与 read_file 使用相同的文件接口。"""
    return sandbox.read_file(path, offset=offset)


@tool(backend="sandbox")
def save_document(name: str, content: str) -> dict:
    """测试函数体改变业务字段后仍按实际目标核对文件版本。"""
    return sandbox.write_file(name + '.txt', content)


class DeclarationTest(TestCase):
    """声明不需要宿主或连接。"""

    def test_signature(self) -> None:
        for spec in sandbox_definitions():
            entry = inspect.unwrap(spec.function)
            self.assertTrue(entry.requires_sandbox)
            names = inspect.signature(entry).parameters.keys()
            self.assertFalse({'auth', 'invoke', 'sandbox'} & names)
            self.assertIn('return sandbox.', inspect.getsource(entry))
            self.assertEqual(entry.__name__, spec.name)
        with self.assertRaises(ValueError):
            tool(backend='unknown')
        with self.assertRaises(TypeError):
            tool(name='alias')

    def test_unsupported_entries_are_rejected_before_registration(self) -> None:
        """普通注册、显式声明、内部包装和动态组注册均拒绝无法按业务约定调用的函数。"""
        def positional(value: int, /) -> int:
            return value

        def generator(value: int) -> Iterator[int]:
            yield value

        async def async_generator(value: int) -> AsyncIterator[int]:
            yield value

        async def coroutine(value: int) -> int:
            return value

        def allowed(value: int, *, scale: int = 1) -> int:
            return value * scale

        with Host(sandbox_directory=None) as host:
            state = host.open_worker('检查')
            before = host.tools.snapshot(state=state).schemas()
            for entry in (positional, generator, async_generator, coroutine):
                with self.subTest(name=entry.__name__):
                    for register in (tool, tool(backend='sandbox'), ToolSpec.from_function):
                        with self.assertRaisesRegex(TypeError, entry.__name__):
                            register(entry)
                    with self.assertRaisesRegex(TypeError, entry.__name__):
                        ToolAdapter([entry])
                    with self.assertRaisesRegex(TypeError, entry.__name__):
                        state.register_tools([allowed, entry])
                    self.assertEqual(host.tools.snapshot(state=state).schemas(), before)
            state.register_tools([allowed])
            call = ToolCall('正常', 'allowed', {'value': 4, 'scale': 3})
            result, = host.tools.execute_tool_calls([call], state=state)
            self.assertEqual(result.content, 12)

        def stream(*, auth: str | None) -> Iterator[int]:
            yield 1

        with self.assertRaisesRegex(TypeError, 'stream'):
            ToolAdapter([credential_tool(stream)])

    def test_optional_plain_functions(self) -> None:
        def increment(number: int) -> int:
            return number + 1

        for entry in (increment, tool(increment), tool()(increment)):
            self.assertIs(entry, increment)
            adapter = ToolAdapter([entry])
            self.assertEqual(adapter.snapshot().model_tools()[0]['function']['description'], '')
            call = ToolCall('普通', 'increment', {'number': 0})
            self.assertEqual(adapter.execute_tool_calls([call])[0].content, 1)

    def test_unavailable_return_type_preserves_input_constraints(self) -> None:
        """装配和扩展都只解析输入，不能因返回类型在运行时不可见而丢失约束。"""
        @tool(backend='sandbox')
        def page(offset: Annotated[int, {'minimum': 0}] = 0) -> TypeCheckingOnly:
            return sandbox.read_file('a', offset=offset)

        def invalid(value: TypeCheckingOnly) -> int:
            return 1

        view = ToolAdapter([page]).snapshot()
        field = view.schemas()['page']['properties']['offset']
        self.assertEqual(field, {'type': 'integer', 'minimum': 0, 'default': 0})
        with self.assertRaisesRegex(ValueError, 'INVALID_TOOL_ANNOTATION: invalid.value'):
            ToolAdapter([invalid])
        with Host(sandbox_directory=None) as host:
            state = host.open_worker('测试')
            state.extensions.add(PurposeExtension())
            state.register_tools([page])
            snap = host.tools.snapshot(state=state, selection=['page'])
            self.assertEqual(snap.schemas()['page']['properties']['offset'], field)
            for value, valid in ((2, True), ('abc', False), (-1, False)):
                call = ToolCall('检查', 'page', {'offset': value, 'purpose': '翻页'})
                self.assertEqual(snap.validate(call) is None, valid)

    def test_limits_for_custom_declaration(self) -> None:
        @tool(backend="sandbox")
        def page(length: Annotated[int, {'maximum': cfg.FILE_READ_MAX_BYTES}]) -> dict:
            """宿主创建前复用同一个原函数。"""
            return sandbox.read_file('a', max_bytes=length)

        def plain(length: Annotated[int, {'maximum': cfg.FILE_READ_MAX_BYTES}]) -> int:
            """普通函数使用相同的动态配置，仍可独立调用。"""
            return length

        with patch.object(cfg, 'FILE_READ_MAX_BYTES', 100):
            first = Host(functions=[page, plain], sandbox_directory=None)
            self.addCleanup(first.close)
        with patch.object(cfg, 'FILE_READ_MAX_BYTES', 101):
            second = Host(functions=[page, plain], sandbox_directory=None)
            self.addCleanup(second.close)
        for host, limit in ((first, 100), (second, 101)):
            state = host.open_worker('测试')
            for name in ('page', 'plain'):
                snap = host.tools.snapshot(state=state, selection=[name])
                props = snap.model_tools()[0]['function']['parameters']['properties']
                self.assertEqual(props['length']['maximum'], limit)
                call = ToolCall('读', name, {'length': 101})
                self.assertEqual(snap.validate(call) is None, limit == 101)

    def test_dynamic_registration_freezes_each_definition(self) -> None:
        """同一组显式定义分两次注册，配置恢复和安装扩展后也应保持各自的限制。"""
        @tool(backend='sandbox')
        def read_page(size: Annotated[int, {'maximum': cfg.FILE_READ_MAX_BYTES}]) -> dict:
            return sandbox.read_file('a', max_bytes=size)

        def plain(size: Annotated[int, {'maximum': cfg.FILE_READ_MAX_BYTES}]) -> int:
            return size

        definitions = [ToolSpec.from_function(fn) for fn in (read_page, plain)]
        with Host(sandbox_directory=None) as first, Host(sandbox_directory=None) as second:
            a, b = first.open_worker('甲'), second.open_worker('乙')
            with patch.object(cfg, 'FILE_READ_MAX_BYTES', 100):
                remove = a.register_tools(definitions)
                old = first.tools.snapshot(state=a, selection=['read_page', 'plain'])
            with patch.object(cfg, 'FILE_READ_MAX_BYTES', 101):
                b.register_tools(definitions)
                current = first.tools.snapshot(state=a, selection=['read_page', 'plain'])
                self.assertEqual(current.schemas(), old.schemas())
            for host, state, maximum in ((first, a, 100), (second, b, 101)):
                for extended in (False, True):
                    if extended:
                        state.extensions.add(PurposeExtension())
                    for name in ('read_page', 'plain'):
                        snap = host.tools.snapshot(state=state, selection=[name])
                        fields = snap.model_tools()[0]['function']['parameters']['properties']
                        self.assertEqual(fields['size']['maximum'], maximum)
                        self.assertEqual('purpose' in fields, extended)
                        args: dict[str, object] = {'size': 101}
                        if extended:
                            args['purpose'] = '测试'
                        self.assertEqual(snap.validate(ToolCall('读', name, args)) is None,
                                         maximum == 101)
            remove()
            with patch.object(cfg, 'FILE_READ_MAX_BYTES', 102):
                a.register_tools(definitions)
            new = first.tools.snapshot(state=a, selection=['plain'])
            self.assertEqual(new.schemas()['plain']['properties']['size']['maximum'], 102)
            self.assertEqual(old.schemas()['plain']['properties']['size']['maximum'], 100)


class SandboxDecoratorTest(TestCase):
    """使用隔离的模拟绑定，工具通过真实适配器调用。"""

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root: Path = Path(directory.name)
        self.session: _Binding = _Binding(self.root, '文件')

    def test_alias_and_business_result(self) -> None:
        @tool(backend="sandbox")
        def excerpt(path: str) -> dict:
            """只返回工具业务结果，不能再派发结果字典。"""
            page = sandbox.read_file(path)
            return {'length': len(page['content'])}

        entries = [*sandbox_definitions(), read_document, excerpt]
        adapter = ToolAdapter(entries)
        snap = adapter.snapshot(['read_document', 'read_file', 'excerpt'])
        calls = [ToolCall(name, name, {'path': '报价'}) for name in
                 ('read_document', 'read_file', 'excerpt')]
        with sandbox_binding(self.session, snap.specs) as binding:
            results = adapter.execute_tool_calls(
                calls, snapshot=snap, binding=binding,
                auth={call.id: self.session.session_id for call in calls},
            )
        self.assertEqual([result.tool_call_id for result in results], [c.id for c in calls])
        self.assertEqual(results[0].content, results[1].content)
        self.assertEqual(results[2].content, {'length': len('报价正文')})
        self.assertEqual(self.session.calls, [('read_file', {'path': '报价', 'offset': 0})] * 3)

    def test_credential_boundary(self) -> None:
        adapter = ToolAdapter([read_document])
        call = ToolCall('c', 'read_document', {'path': '甲'})
        snap = adapter.snapshot()
        self.assertEqual(set(snap.schemas()['read_document']['properties']), {'path', 'offset'})
        for key in ('auth', 'invoke', 'sandbox'):
            forged = ToolCall('假', call.name, {'path': '甲', key: '伪造'})
            self.assertEqual(snap.validate(forged)['error']['code'], 'INVALID_TOOL_ARGUMENTS')
        denied, = adapter.execute_tool_calls([call], auth=self.session.session_id)
        self.assertEqual(denied.content['error']['code'], 'PERMISSION_DENIED')
        with sandbox_binding(self.session, snap.specs) as binding:
            for auth in (None, '旧代'):
                result, = adapter.execute_tool_calls([call], binding=binding, auth=auth)
                self.assertEqual(result.content['error']['code'], 'PERMISSION_DENIED')
        self.assertFalse(self.session.calls)

    def test_dynamic_registration_and_receipts(self) -> None:
        @tool(backend="sandbox")
        def summary(path: str) -> dict:
            """只返回摘要。"""
            return {'summary': sandbox.read_file(path)['content'][:1]}

        with Host(sandbox_directory=None) as host:
            state = host.open_worker('文件')
            bound = state.attach_sandbox(self.session.manager, auth=self.session.session_id)
            remove = state.register_tools([read_document, save_document, summary])
            snap = host.tools.snapshot(state=state)
            calls = [
                ToolCall('摘要', 'summary', {'path': '甲.txt'}),
                ToolCall('全文', 'read_document', {'path': '甲.txt'}),
            ]
            partial, full = host.tools.execute_tool_calls(
                calls, state=state, snapshot=snap, auth=bound.credentials(calls, snap),
            )
            bound.confirm_result('摘要', partial.content)
            self.assertEqual(self.session.reads, [])
            bound.confirm_result('全文', full.content)
            self.assertEqual(self.session.reads, ['全文'])
            row = bound.ledger.find_call('全文')
            self.assertEqual((row['tool'], row['action']), ('read_document', 'read_file'))
            writes = [ToolCall(cid, 'save_document', {'name': '甲', 'content': cid})
                      for cid in ('第一笔', '第二笔')]
            host.tools.execute_tool_calls(
                writes, state=state, snapshot=snap, auth=bound.credentials(writes, snap),
            )
            self.assertEqual(self.session.written, ['已读版本', '已读版本'])
            remove()
            stale, = host.tools.execute_tool_calls(
                [calls[1]], state=state, snapshot=snap, auth=self.session.session_id,
            )
            self.assertEqual(stale.content['error']['code'], 'TOOL_REVOKED')

    def test_parallel_scopes_and_expiry(self) -> None:
        saved: list[Context] = []
        barrier = Barrier(2)

        @tool(backend="sandbox")
        def synchronized(path: str) -> dict:
            """同时进入函数，保存上下文以检查调用后销毁。"""
            saved.append(copy_context())
            barrier.wait(timeout=5)
            return sandbox.read_file(path)

        adapter = ToolAdapter([synchronized])
        sessions = [self.session, _Binding(self.root, '其他')]

        def run(session: _Binding) -> None:
            name = session.binding.agent_id
            call = ToolCall('同号', 'synchronized', {'path': name})
            with sandbox_binding(session, adapter.snapshot().specs) as binding:
                result, = adapter.execute_tool_calls(
                    [call], binding=binding, auth=session.session_id,
                )
                self.assertTrue(result.content['success'])
            self.assertEqual(session.calls, [('read_file', {'path': name, 'offset': 0})])

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, sessions))
        for context in saved:
            with self.assertRaises(RuntimeError):
                context.run(sandbox.list_jobs)
        with self.assertRaises(RuntimeError):
            sandbox.list_jobs()

    def test_copied_context_cannot_borrow_another_thread(self) -> None:
        """复制上下文的子线程不能在原调用返回前抢占操作。"""
        @tool(backend="sandbox")
        def scoped() -> dict:
            with ThreadPoolExecutor(max_workers=1) as pool:
                with self.assertRaises(RuntimeError):
                    pool.submit(copy_context().run, sandbox.list_jobs).result(timeout=5)
            return sandbox.read_file('本线程')

        adapter = ToolAdapter([scoped])
        with sandbox_binding(self.session, adapter.snapshot().specs) as binding:
            result, = adapter.execute_tool_calls(
                [ToolCall('作用域', 'scoped', {})], binding=binding, auth=self.session.session_id,
            )
        self.assertEqual(result.content['content'], '报价正文')
        self.assertEqual([name for name, _ in self.session.calls], ['read_file'])

    def test_legacy_receipt(self) -> None:
        with closing(connect(self.root)) as db, db:
            db.execute('CREATE TABLE harness_receipts (agent, session, generation, call, tool, '
                       'result, digest, observed, acknowledged, resume, live, task_scope)')
            db.execute("INSERT INTO harness_receipts(tool) VALUES('powershell')")
        DeliveryLedger(self.root, '甲', '测试', 1, project='项目', task='事项')
        with closing(connect(self.root)) as db:
            row = db.execute('SELECT tool, action FROM harness_receipts').fetchone()
            self.assertEqual(tuple(row), ('powershell', 'powershell'))

    def test_reader_uses_current_definition(self) -> None:
        """两种装配顺序都走受控读取，撤销后同名工具不能继承旧入口。"""
        directory = self.root / 'screenshots'
        directory.mkdir()
        image = directory / 'sample.png'
        Image.new('RGB', (1, 1)).save(image)
        path = '/workspace/evidence/screenshots/sample.png'
        call = ToolCall('图', 'view_image', {'path': path})

        @tool(backend='sandbox')
        def view_image(path: str) -> dict:
            """同名替换为另一种沙箱工具，必须使用新定义对应的接口。"""
            return sandbox.read_file(path)

        for order in ('先注册', '先挂载'):
            with self.subTest(order=order), Host(functions=[], sandbox_directory=None) as host:
                state = host.open_worker(order)
                state.context_directory = self.root
                state.image_inputs_enabled = True
                session = _Binding(self.root, order)
                if order == '先注册':
                    remove = state.register_tools([bind_view_image()])
                bound = state.attach_sandbox(session.manager, auth=session.session_id)
                if order == '先挂载':
                    remove = state.register_tools([bind_view_image()])
                snap = host.tools.snapshot(state=state)
                auth = bound.credentials([call], snap)
                with patch.object(
                    session, 'read_image_bytes', wraps=session.read_image_bytes,
                ) as read:
                    denied, = host.tools.execute_tool_calls([call], state=state, auth=auth)
                    self.assertEqual(denied.content['error']['code'], 'IMAGE_READ_DENIED')
                    read.return_value = image.read_bytes()
                    ok, = host.tools.execute_tool_calls([call], state=state, auth=auth)
                    self.assertTrue(ok.content['success'])
                    self.assertEqual(read.call_args.kwargs['auth'], session.session_id)
                    remove()
                    state.register_tools([view_image])
                    stale, = host.tools.execute_tool_calls(
                        [call], state=state, auth=auth, snapshot=snap,
                    )
                    self.assertEqual(stale.content['error']['code'], 'TOOL_REVOKED')
                    fresh, = host.tools.execute_tool_calls([call], state=state, auth=auth)
                    self.assertEqual(fresh.content.get('content'), '报价正文')
                    self.assertEqual(read.call_count, 2)
                    self.assertEqual([name for name, _ in session.calls], ['read_file'])

    def test_extensions_share_one_operation_per_call(self) -> None:
        """扩展重复转发或变换重复执行时，每个原调用至多发起一次操作。"""
        def twice(context: CallContext, forward: Callable[[], ToolMessage]) -> ToolMessage:
            forward()
            return forward()

        def repeat(function: Callable) -> Callable:
            @wraps(function)
            def wrapped(**kwargs: object) -> object:
                function(**kwargs)
                return function(**kwargs)

            return wrapped

        for mode in ('around', 'transform'):
            with self.subTest(mode=mode), Host(sandbox_directory=None) as host:
                session = _Binding(self.root, mode)
                state = host.open_worker(mode)
                state.attach_sandbox(session.manager, auth=session.session_id)
                if mode == 'around':
                    state.extensions.add(InputExtension(
                        id='repeat', field='extra', required=False, around=twice,
                        schema={'type': 'string'}, annotation=str,
                    ))
                else:
                    state.restrict_tools(
                        ['read_file', 'write_file', 'powershell'], transform=repeat,
                    )
                calls = [
                    ToolCall('读一', 'read_file', {'path': '甲'}),
                    ToolCall('读二', 'read_file', {'path': '乙'}),
                    ToolCall('写', 'write_file', {'path': '甲', 'content': '内容'}),
                    ToolCall('启动', 'powershell', {
                        'command': 'echo mock', 'yield_time_ms': 0, 'timeout_ms': 1000,
                    }),
                ]
                messages = host.tools.execute_tool_calls(
                    calls, state=state, auth={c.id: session.session_id for c in calls},
                )
                self.assertEqual([op for op, _ in session.calls], [c.name for c in calls])
                self.assertEqual([args['path'] for _, args in session.calls[:2]], ['甲', '乙'])
                self.assertEqual([m.tool_call_id for m in messages], [c.id for c in calls])
                for message in messages:
                    self.assertEqual(message.content['error']['code'], 'TOOL_EXECUTION_ERROR')
                    self.assertEqual(message.content['outcome'], 'unknown')

    def test_one_action_and_cleanup(self) -> None:
        @tool(backend="sandbox")
        def two_calls() -> dict:
            """第二次动作不能复用第一次写入的调用号。"""
            sandbox.write_file('第一份', '甲')
            return sandbox.write_file('第二份', '乙')

        adapter = ToolAdapter([two_calls, read_document])
        with sandbox_binding(self.session, adapter.snapshot().specs) as binding:
            failed, valid = adapter.execute_tool_calls(
                [ToolCall('写', 'two_calls', {}), ToolCall('读', 'read_document', {'path': 'a'})],
                binding=binding, auth={'写': self.session.session_id, '读': self.session.session_id},
            )
            self.assertEqual(failed.content['error']['code'], 'TOOL_EXECUTION_ERROR')
            self.assertEqual(failed.content['outcome'], 'unknown')
            self.assertTrue(valid.content['success'])
            reused, = adapter.execute_tool_calls(
                [ToolCall('写', 'read_document', {'path': 'a'})],
                binding=binding, auth=self.session.session_id,
            )
            self.assertEqual(reused.content['error']['code'], 'REQUEST_CONFLICT')
        self.assertEqual([name for name, _ in self.session.calls], ['write_file', 'read_file'])
        with self.assertRaises(RuntimeError):
            sandbox.list_jobs()

    def test_alias_job_recovery_and_input_redaction(self) -> None:
        """按真正的启动动作补送结果，按模型工具名归档，诊断日志不记录输入别名。"""
        @tool(backend="sandbox")
        def launch() -> dict:
            return sandbox.powershell('echo mock', 0, 1000)

        @tool(backend="sandbox")
        def answer(job: int, text: str) -> dict:
            return sandbox.write_stdin(job, text)

        with Host(sandbox_directory=None) as host:
            state = host.open_worker('文件')
            state.register_tools([launch, answer])
            bound = state.attach_sandbox(self.session.manager, auth=self.session.session_id)
            start = ToolCall('启动', 'launch', {})
            result, = host.tools.execute_tool_calls(
                [start], state=state, auth=self.session.session_id,
            )
            self.assertEqual(result.content['job_id'], 1)
            submit = ToolCall('回答', 'answer', {'job': 1, 'text': '模拟输入正文'})
            with patch('agent_org.harness.capabilities.tools.adapter.record') as record:
                reply, = host.tools.execute_tool_calls(
                    [submit], state=state, auth=self.session.session_id,
                )
            self.assertEqual(reply.content['job_id'], result.content['job_id'])
            self.assertEqual(reply.content['status'], 'running')
            self.assertTrue(record.called)
            self.assertNotIn('模拟输入正文', repr(record.call_args_list))
            self.assertEqual(self.session.calls[-1][1]['input'], '模拟输入正文')
            bound.ledger.interrupted()
            row, = bound.ledger.pending(resume=True)
            self.assertEqual((row['tool'], row['action']), ('launch', 'powershell'))
            self.assertEqual(bound.recovered(start).content, result.content)
            self.assertEqual(len(self.session.calls), 2)

    def test_bad_output_stays_out_of_history_and_ledger(self) -> None:
        """隔离一个已执行但返回值无法传输的工具，保留同批结果和续聊能力。"""
        @tool(backend='sandbox')
        def verify() -> dict:
            sandbox.powershell('echo mock', 0, 1000)
            return {'filename': Path('内部文件名')}

        def plain() -> dict:
            return {'filename': Path('内部文件名')}

        def echo() -> str:
            return '保留'

        calls = [ToolCall(name, name, {}) for name in ('verify', 'plain', 'echo')]
        adapter = ToolAdapter([verify, plain, echo])
        with sandbox_binding(self.session, adapter.snapshot().specs) as binding:
            bad, other, good = adapter.execute_tool_calls(
                calls, binding=binding, auth={'verify': self.session.session_id},
            )
        for result in (bad, other):
            self.assertEqual(result.content['error']['code'], 'INVALID_TOOL_RESULT')
            self.assertNotIn('内部文件名', str(result.content))
        self.assertEqual(good.content, '保留')

        with Host(sandbox_directory=None) as host:
            state = host.open_worker('文件')
            state.register_tools([verify, plain])
            bound = state.attach_sandbox(self.session.manager, auth=self.session.session_id)
            session = ConversationSession('测试', self.root / 'bad-output.jsonl')
            first = _Replay([ToolCall('一', 'verify', {'purpose': '检查'}),
                             ToolCall('二', 'plain', {'purpose': '检查'}), None])
            for model in (first, _Replay([None])):
                session.run('继续', model=model, state=state, adapter=host.tools,
                            cancel_event=Event())
                self.assertNotIn('内部文件名', json.dumps(model.requests, ensure_ascii=False))
                results = [m for m in session.history if isinstance(m, ToolMessage)]
                self.assertEqual([m.tool_call_id for m in results], ['一', '二'])
                for result in results:
                    self.assertEqual(result.content['error']['code'], 'INVALID_TOOL_RESULT')
            self.assertTrue(bound.ledger.find_call('一')['acknowledged'])
            self.assertFalse(bound.ledger.pending(resume=True))
            self.assertEqual(len(self.session.calls), 2)

    def test_three_protocols(self) -> None:
        """分别转换三套模型格式，验证没有凭证、默认参数或回执配对差异。"""
        adapter = ToolAdapter([read_document])
        snap = adapter.snapshot()
        name = 'read_document'
        args = {'path': '报价'}
        encoded = json.dumps(args)
        responses = {
            'openai-completions': {'choices': [{'finish_reason': 'tool_calls', 'message': {
                'tool_calls': [{'id': 'chat', 'type': 'function', 'function': {
                    'name': name, 'arguments': encoded,
                }}],
            }}]},
            'openai-responses': {'status': 'completed', 'output': [{
                'type': 'function_call', 'call_id': 'responses', 'name': name, 'arguments': encoded,
            }]},
            'anthropic-messages': {'stop_reason': 'tool_use', 'content': [{
                'type': 'tool_use', 'id': 'messages', 'name': name, 'input': args,
            }]},
        }
        with sandbox_binding(self.session, snap.specs) as binding:
            for protocol, raw in responses.items():
                with self.subTest(protocol=protocol):
                    model = ProtocolModel(
                        'fixture', '测试', protocol=protocol, base_url='https://fixture.invalid/v1',
                    )
                    self.addCleanup(model.client.close)
                    model.bind_snapshot(snap.model_tools())
                    first = model.prepare([], model.codec(), stream=False)
                    item, = first['tools']
                    fields = item.get('function', item)
                    schema = fields.get('parameters', fields.get('input_schema'))
                    self.assertEqual(set(schema['properties']), {'path', 'offset'})
                    reply = model.codec().parse(raw)
                    result, = adapter.execute_tool_calls(
                        reply.tool_calls, binding=binding, auth=self.session.session_id,
                    )
                    self.assertEqual(result.tool_call_id, reply.tool_calls[0].id)
                    body = model.prepare([reply, result], model.codec(), stream=False)
                    content = json.dumps(body, ensure_ascii=False)
                    self.assertIn('报价正文', content)
                    self.assertNotIn(self.session.session_id, content)
