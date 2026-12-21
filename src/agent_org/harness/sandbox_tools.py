'''为宿主注册公共沙箱工具并挂载 Worker 绑定，转换短编号并保留真实调用归属。'''
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
import json
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from agent_org.sandbox.contracts import SandboxError
from agent_org.sandbox.session import TOOL_OPERATIONS as OPERATIONS, unbound_tool

from . import configuration as cfg
from .context.messages import ToolCall, ToolMessage
from .sandbox_delivery import DeliveryLedger, quiet_generation, result_digest, result_pages
from .sandbox_scheduler import scheduler_for
from .capabilities.tools.batch import BatchInput, CredentialHook
from .capabilities.tools.contracts import runtime_tool
from .capabilities.tools.schema import function_to_tool

if TYPE_CHECKING:
    from agent_org.sandbox import SandboxSession, SandboxManager
    from .agent_loop.loop import AgentLoop
    from .capabilities.tools.scope import WorkerSnapshot
    from .runtime import WorkerRuntime


# 公开端按字段投影。后端增加进程句柄、私有目录等诊断字段时不会自动泄露。
PUBLIC_FIELDS = frozenset({
    'success', 'error', 'status', 'wake_reason', 'message', 'exists', 'complete', 'content',
    'offset', 'start_offset', 'next_offset', 'size', 'size_bytes', 'total_bytes',
    'bytes_read', 'bytes_written',
    'command_summary', 'stdout', 'stderr', 'start_cursor', 'next_cursor', 'earliest_cursor',
    'output_cursor', 'missing_range', 'output_truncated', 'output_complete', 'output_incomplete',
    'output_generation', 'last_no_change_notified_generation', 'no_change_timeout_seconds',
    'seconds_since_last_output', 'elapsed_seconds', 'started_at', 'finished_at', 'last_output_at',
    'last_input_at', 'last_progress_at', 'last_health_check_at', 'health_status', 'health_reason',
    'process_group_exited', 'exit_code', 'termination_reason', 'interaction_state',
    'interaction_required', 'prompt', 'choices', 'source', 'output_range', 'input_status',
    'submitted', 'detected_at', 'observed_at', 'io_mode', 'deadline', 'timeout_ms', 'has_more',
})

# 同一进程的宿主通过状态目录独占所有权。一个绑定只允许所属 Worker 接管回合中断与审批等待。
_owners: WeakValueDictionary[tuple[Path, str], SandboxTools] = WeakValueDictionary()
_owner_lock = Lock()


def sandbox_arguments(state: WorkerRuntime, auth: str | None) -> dict[str, object]:
    """只提供目标入口和上层传入的凭证，不从挂载中补取默认值。"""
    bound = state.sandbox_tools
    return {'invoke': bound.invoke if bound is not None else unbound_tool, 'auth': auth}


def bind_sandbox_tool(entry: Callable) -> Callable:
    '''包装公共定义，调用时透传本次凭证。例如 bind_sandbox_tool(read_file)。'''
    function = runtime_tool(entry, ('invoke', 'auth'), sandbox_arguments)
    function.requires_sandbox = True
    if entry.__name__ == 'powershell' and not cfg.JOB_NO_CHANGE_ENABLED:
        schema = function_to_tool(function)['function']['parameters']
        schema['properties'].pop('no_change_timeout_seconds')
        function.mcp_input_schema = schema
    # 等待或审批期间可以归还整个 Agent 的名额。其余同批调用在安全边界排队。
    function.scheduling_barrier = True
    return function


def mount_sandbox(
    worker: WorkerRuntime, manager: SandboxManager, *, auth: str,
) -> SandboxTools:
    '''按可信绑定挂载一代沙箱。例如 mount_sandbox(state, manager, auth=sid)。
    先验证归属与在途读取，再安装批次钩子。关闭工具作用域仅解绑，沙箱会话由宿主关闭。
    '''
    session = manager.session(auth)
    scope = worker.scope
    if session.binding.agent_id != worker.worker_id:
        raise ValueError('SANDBOX_WORKER_MISMATCH')
    with scope._lock:
        if scope.closed:
            raise ValueError('TOOL_ADAPTER_CLOSED')
        readers = {
            spec.name for spec in scope.registry.specs()
            if getattr(spec.function, 'uses_binding_reader', False)
            or getattr(spec.function, 'requires_sandbox', False)
        }
        if scope.busy(readers):
            raise ValueError('PLUGIN_BUSY: 请在沙箱调用完成后更换绑定。')
        task = (session.binding.project_id, session.binding.task_id)
        if worker._task_key is not None and worker._task_key != task:
            raise ValueError('SANDBOX_TASK_MISMATCH')
        previous = worker.sandbox_tools
        if previous is not None:
            if not previous.session.closed:
                raise ValueError('SANDBOX_ALREADY_BOUND')
            previous.close()
        bound = SandboxTools(session)
        bound.install(worker)
        worker.sandbox_tools = bound
        worker._task_key = task
        if previous is None:
            # 只登记一次，重绑后通过当前引用发出中断，避免保留旧绑定。
            def interrupt() -> None:
                '''回合取消时调用 interrupt()，解除当前代的等待。'''
                if worker.sandbox_tools is not None:
                    worker.sandbox_tools.interrupt()

            def release() -> None:
                '''运行时收尾时调用 release()，卸下当前代回调。'''
                if worker.sandbox_tools is not None:
                    worker.sandbox_tools.close()

            worker.add_cleanup(release, interrupt=interrupt)
        return bound


class SandboxTools:
    '''管理单个 Worker 的沙箱绑定。示例：tools = state.attach_sandbox(manager, auth=sid)。'''

    def __init__(self, session: SandboxSession) -> None:
        '''连接既有绑定的持久短编号表和调度队列。示例：SandboxTools(session)。'''
        self.session = session
        self.agent_id = session.binding.agent_id
        self.ledger = DeliveryLedger(
            session.manager.state_directory, self.agent_id, session.session_id, session.generation,
            project=session.binding.project_id, task=session.binding.task_id,
        )
        self.scheduler = scheduler_for(session.manager.state_directory)
        self._dispatch: ContextVar[
            tuple[ToolCall, str | None | SandboxError, dict[str, int]] | None
        ] = ContextVar('sandbox_dispatch', default=None)
        self._resources = ExitStack()
        self._lock = Lock()
        self._candidates: set[str] = self.ledger.active_jobs()
        self._loop: AgentLoop | None = None
        self._users: int = 0
        self._remove_hook: Callable[[], None] | None = None
        self._closing: bool = False
        self.detached = False
        self._owner_key = (session.manager.state_directory.resolve(), session.session_id)

    def _release_owner(self) -> None:
        '''解除本次绑定的会话回调。示例：安装回滚或关闭后释放这一代的占用。'''
        with _owner_lock:
            if _owners.get(self._owner_key) is self:
                del _owners[self._owner_key]
            if self.session.interrupt_agent == self.interrupt_agent:
                self.session.interrupt_agent = lambda: None
                self.session.approval_wait = nullcontext

    def install(self, state: WorkerRuntime) -> None:
        """为本会话挂载批次与中断回调。例如在 state.attach_sandbox 时接管该代等待。"""
        if self.session.closed:
            raise ValueError('SANDBOX_SESSION_CLOSED')
        operations = self.session.describe()['operations']
        with ExitStack() as preparing:
            with _owner_lock:
                previous = _owners.get(self._owner_key)
                if previous is not None and not previous.session.closed:
                    raise ValueError('SANDBOX_ADAPTER_ALREADY_BOUND')
                _owners[self._owner_key] = self
            preparing.callback(self._release_owner)
            tool_ids = frozenset(
                spec.id for spec in state.registry.specs()
                if getattr(spec.function, 'requires_sandbox', False)
                or getattr(spec.function, 'uses_binding_reader', False)
            )
            self._remove_hook = state.scope.install_hook(
                CredentialHook(tool_ids, self.before_tool_batch),
            )
            preparing.callback(self._detach_hook)
            if operations['command.control'] == 'allow':
                preparing.callback(self.session.subscribe_events(self.event))
            self.session.interrupt_agent = self.interrupt_agent
            self.session.approval_wait = lambda: self.scheduler.waiting('WAITING_APPROVAL')
            self._resources = preparing.pop_all()

    def description(self) -> dict[str, object]:
        '''读当前真实授权；已关闭的对象不再访问宿主句柄。示例：snapshot 只调用一次。'''
        if self.session.closed or self._closing:
            return {'operations': {}, 'model_description': '本次 Windows 沙箱工具挂载已关闭。'}
        return self.session.describe()

    def credentials(
        self, calls: Sequence[ToolCall], snapshot: WorkerSnapshot,
    ) -> dict[str, str]:
        """由可信回合入口为本次沙箱调用提供凭证。例如 bound.credentials(calls, snap)。

        calls 为已解析的调用序列，snapshot 是原发布定义。仅依赖可信标记，不能仅凭
        同名函数取得内部凭证。返回值按调用 ID 索引，严禁写入模型参数或历史。
        """
        targets = {
            spec.name for spec in snapshot.specs
            if getattr(spec.function, 'requires_sandbox', False)
            or getattr(spec.function, 'uses_binding_reader', False)
        }
        return {call.id: self.session.session_id for call in calls if call.name in targets}

    def model_description(self, description: dict[str, object], visible: set[str]) -> str:
        '''同时反映权限绑定与本轮发布目录。例如只勾选读取时显示实际可调用工具。'''
        expected = set(OPERATIONS)
        if expected <= visible:
            return description['model_description']
        labels = {'allow': '允许', 'ask': '需审批', 'deny': '禁止'}
        enabled: list[str] = []
        for name in sorted(visible & (set(OPERATIONS) | {'view_image'})):
            operation = 'fs.read' if name == 'view_image' else OPERATIONS[name]
            decision = description['operations'].get(operation)
            if decision in labels:
                enabled.append(f'{name}（{labels[decision]}）')
        scope = description.get('model_scope') or description.get('scope') or 'Windows 本机沙箱'
        text = f'{str(scope).rstrip("。")}。本轮发布的本机工具为{"、".join(enabled) or "无"}。'
        if 'powershell' in visible:
            text += ('可接收后端的明确交互请求。' if description.get('explicit_interactions')
                     else '交互线索来自程序输出。')
        return text

    def event(self, event: dict[str, object]) -> None:
        '''只按匹配身份的事件更新候选集。示例：JOB_NO_OUTPUT 在请求前再查当前代次。'''
        if (event.get('session_id') != self.session.session_id
                or event.get('binding_generation') != self.session.generation
                or event.get('agent_id') != self.agent_id):
            return
        job = event.get('job_id')
        if not isinstance(job, str):
            return
        with self._lock:
            if event.get('type') in {'JOB_COMPLETED', 'JOB_FAILED', 'JOB_CANCELLED', 'JOB_TIMED_OUT'}:
                self._candidates.discard(job)
            elif event.get('type') in {'JOB_NO_OUTPUT', 'INTERACTION_REQUIRED'}:
                self._candidates.add(job)

    def candidate_jobs(self) -> tuple[str, ...]:
        '''取得需要复核提醒的作业。示例：for job in bound.candidate_jobs(): ...。'''
        with self._lock:
            return tuple(sorted(self._candidates))

    def interrupt(self) -> None:
        '''只解除前台调用或队列等待。示例：AgentLoop 中断当前回合时调用。'''
        self.scheduler.wake()
        if not self.detached:
            self.session.interrupt_wait()

    def interrupt_agent(self) -> None:
        '''宿主暂停或关闭时唤醒名额等待并中断在途模型流。示例：session.pause() 触发。'''
        with self._lock:
            loop = self._loop
        if loop is not None:
            loop.request_cancel()
        self.scheduler.wake()

    @contextmanager
    def _using_binding(self) -> Iterator[None]:
        '''在途回合或工具仍归原适配器。示例：退出最后一个调用时完成延后的卸载。'''
        with self._lock:
            if self._closing or self.detached:
                raise SandboxError('SESSION_INACTIVE', '沙箱工具挂载已关闭')
            self._users += 1
        try:
            yield
        finally:
            with self._lock:
                self._users -= 1
                release = self._closing and self._users == 0
            if release:
                self._release_resources()

    @contextmanager
    def turn(self, loop: AgentLoop) -> Iterator[None]:
        '''将完整模型回合登记为在途操作。示例：with bound.turn(loop): loop.run(...)。'''
        with self._lock:
            if self._loop is not None:
                raise RuntimeError('AGENT_TURN_BUSY')
            self._loop = loop
        try:
            with (
                self._using_binding(),
                self.session.dispatch_scope(),
                self.scheduler.turn(self.agent_id, loop.cancel_event),
            ):
                try:
                    yield
                finally:
                    if loop.cancel_event.is_set():
                        self.ledger.interrupted()
        finally:
            with self._lock:
                self._loop = None

    def _detach_hook(self) -> None:
        """撤下旧代前置入口；原批次按已持有的上下文收尾。例如关闭或换代时调用。"""
        with self._lock:
            remove, self._remove_hook = self._remove_hook, None
        if remove is not None:
            remove()

    def close(self) -> None:
        '''卸载该 Worker 的回调与订阅；沙箱会话由宿主管理。例如 host.close_worker(state)。'''
        if self.detached:
            return
        self._detach_hook()
        with self._lock:
            if self._closing:
                return
            self._closing = True
            if self._users:
                return
        self._release_resources()

    def _release_resources(self) -> None:
        '''卸载本代注册和订阅。例如宿主保留会话时，下一适配器可以接管原作业。'''
        # 同一 Python 宿主可重新打开已 shutdown 的管理器。迟到的旧适配器关闭不能作废新作业。
        with _owner_lock:
            if _owners.get(self._owner_key) is self and self.session.closed:
                self.ledger.invalidate()
        self._resources.close()
        self.detached = True

    def freeze(
        self, calls: Sequence[ToolCall], auth: Mapping[str, str | None],
    ) -> dict[str, str | None | SandboxError]:
        '''在批次派发前固定修改条件。示例：两次覆盖同一文件均使用同一份旧版本。'''
        fixed: dict[str, str | None | SandboxError] = {}
        for call in calls:
            if (call.name != 'write_file' or not isinstance(call.arguments, dict)
                    or not isinstance(call.arguments.get('path'), str)):
                continue
            try:
                with self.session.admission(auth.get(call.id)):
                    fixed[call.id] = self.session.freeze_write(call.arguments['path'])
            except SandboxError as exc:
                fixed[call.id] = exc
        return fixed

    def prepare_batch(
        self, calls: Sequence[ToolCall], auth: Mapping[str, str | None],
    ) -> Callable[[ToolCall], AbstractContextManager[None]]:
        '''固定批次内的写条件并共享静默事件进度。例如 scope = bound.prepare_batch(calls, auth)。'''
        fixed = self.freeze(calls, auth)
        quiet: dict[str, int] = {}
        def scope(call: ToolCall) -> AbstractContextManager[None]:
            '''仅为本地受保护工具提供调用元数据，例如第三方 MCP 继续独立派发。'''
            if call.name in OPERATIONS or call.name == 'view_image':
                return self.dispatch(call, fixed.get(call.id), quiet)
            return nullcontext()

        return scope

    @contextmanager
    def before_tool_batch(
        self, batch: BatchInput, auth: Mapping[str, str | None],
    ) -> Iterator[Callable[[ToolCall], AbstractContextManager[None]]]:
        """固定本代本批的写入条件。示例：宿主按沙箱定义 ID 注册此处理器。"""
        with self._using_binding():
            yield self.prepare_batch(batch.calls, auth)

    def model_screenshot(self, path: Path, limit: int) -> bytes:
        """投递已确认的截图引用时，宿主以本代身份重新申请读取。"""
        return self.read_screenshot(path, limit, auth=self.session.session_id)

    def read_screenshot(self, path: Path, limit: int, *, auth: str | None) -> bytes:
        """用本次 auth 读取 path，最多 limit 字节。无权限时抛出 PermissionError。

        例如 bound.read_screenshot(path, 4096, auth=sid) 返回已获准的小图字节。
        """
        try:
            with self._using_binding():
                return self.session.read_image_bytes(path, limit, auth=auth)
        except SandboxError as exc:
            raise PermissionError('截图读取未获授权') from exc

    @contextmanager
    def dispatch(
        self, call: ToolCall, condition: str | None | SandboxError, quiet_in_batch: dict[str, int],
    ) -> Iterator[None]:
        '''在同一线程内把可信标识交给工具。示例：with bound.dispatch(call, version, batch_quiet): ...。'''
        with self._using_binding():
            context = self._dispatch.set((call, condition, quiet_in_batch))
            try:
                yield
            finally:
                self._dispatch.reset(context)

    def project(self, raw: Mapping[str, object], *, live: bool = True) -> dict[str, object]:
        '''以本 Agent 短编号生成模型可见快照。示例：project(runtime_page)['job_id']。'''
        result = {key: value for key, value in raw.items() if key in PUBLIC_FIELDS}
        for kind in ('job', 'interaction'):
            key = kind + '_id'
            identifier = raw.get(key)
            if isinstance(identifier, str) and identifier:
                result[key] = self.ledger.local_id(kind, identifier, live=live)
        if isinstance(raw.get('jobs'), list):
            jobs: list[dict[str, object]] = []
            for row in raw['jobs']:
                if isinstance(row, dict):
                    summary = self.project(row, live=live)
                    if isinstance(row.get('command'), str):
                        command = ' '.join(row['command'].split())
                        summary['command_summary'] = command[:cfg.JOB_COMMAND_SUMMARY_CHARS]
                    jobs.append(summary)
            result['jobs'] = jobs
        return result

    def invoke(
        self, name: str, arguments: dict[str, object], *, auth: str | None,
    ) -> dict[str, object]:
        '''校验短编号，调用绑定会话并记录有限回执。示例：由 read_job_output(1) 转入此处。'''
        context = self._dispatch.get()
        if context is None or context[0].name != name:
            raise RuntimeError('沙箱工具须由已准入的工具调用派发')
        call, condition, quiet_in_batch = context
        if isinstance(condition, SandboxError):
            return condition.result()
        try:
            # 作业编号和回执属于本代会话，使用前由沙箱核对本次凭证。
            with self.session.admission(auth):
                return self._invoke(name, arguments, auth, call, condition, quiet_in_batch)
        except SandboxError as error:
            return error.result()

    def _invoke(
        self, name: str, arguments: dict[str, object], auth: str | None, call: ToolCall,
        condition: str | None, quiet_in_batch: dict[str, int],
    ) -> dict[str, object]:
        """在原会话内转换作业编号，保留调用号与后端回执。"""
        params = {key: value for key, value in arguments.items() if value is not None}
        if isinstance(call.arguments, dict) and 'purpose' in call.arguments:
            params['purpose'] = call.arguments['purpose']
        options: dict[str, object] = {}
        try:
            if name == 'write_file':
                options['condition'] = condition
            if 'job_id' in params:
                job = self.ledger.resolve('job', params['job_id'])
                params['job_id'] = job['internal']
                if name == 'read_job_output':
                    params.setdefault('cursor', job['cursor'])
            if 'interaction_id' in params:
                params['interaction_id'] = self.ledger.resolve(
                    'interaction', params['interaction_id'],
                )['internal']
            if name == 'wait_job':
                jobs = [self.ledger.resolve('job', item) for item in params['job_ids']]
                params['job_ids'] = [row['internal'] for row in jobs]
                # 同批较早工具已携带的事件无需再次解除另一个等待。跨批送达仍以请求回执为准。
                options['delivered_no_output'] = {
                    row['internal']: max(row['quiet'], quiet_in_batch.get(row['internal'], -1))
                    for row in jobs
                }
                options['cursors'] = {row['internal']: row['cursor'] for row in jobs}
        except LookupError as error:
            return {'success': False, 'error': {'code': 'UNKNOWN_REFERENCE', 'message': str(error)}}
        self.ledger.begin(call.id, name)
        waiting = self.scheduler.waiting('WAITING_TOOL') if name == 'wait_job' else nullcontext()
        with waiting:
            raw = self.session.execute(name, params, call.id, auth=auth, **options)
            result = self.project(raw)
            for page in result_pages(raw):
                quiet = quiet_generation(page)
                internal = page.get('job_id')
                if quiet is not None and isinstance(internal, str):
                    quiet_in_batch[internal] = quiet
            paused = name in {'powershell', 'wait_job'} and (
                raw.get('wake_reason') == 'interrupted' or
                (self._loop is not None and self._loop.cancel_event.is_set())
            )
            self.ledger.result(call.id, result, resume=paused)
        return result

    def recovered(self, call: ToolCall) -> ToolMessage:
        '''只为原调用补配对回执，核对已启动、未派发和结果待确认。示例：recovered(call)。'''
        row = self.ledger.find_call(call.id)
        if row is not None and row['tool'] == call.name and row['result'] is not None:
            result = json.loads(row['result'])
        elif row is None or row['session'] == self.session.session_id:
            raw = self.session.receipt(call.id)
            if raw is not None:
                result = self.project(raw, live=row is None or bool(row['live']))
                self.ledger.begin(call.id, call.name)
                self.ledger.result(call.id, result, resume=call.name in {'powershell', 'wait_job'})
            elif row is not None and row['digest'] is not None:
                result = {'success': False, 'status': 'result_unavailable', 'error': {
                    'code': 'RESULT_BODY_UNAVAILABLE', 'message': '已执行的原调用正文未保留，请重新读取。',
                }}
            else:
                result = {'success': False, 'status': 'not_started', 'error': {'code': 'NOT_DISPATCHED'}}
        else:
            result = {'success': False, 'status': 'state_unknown',
                      'error': {'code': 'PREVIOUS_BINDING_STATE_UNKNOWN'}}
        return ToolMessage(call.id, result)

    def confirm_result(self, call_id: str, value: dict[str, object]) -> None:
        '''由可信交付边界确认结果。示例：完整送达 result 后传入其 call_id 与正文。'''
        row = self.ledger.find_call(call_id)
        if (row is None or row['session'] != self.session.session_id
                or row['acknowledged'] or row['digest'] != result_digest(value)):
            return
        if row['tool'] == 'read_file':
            self.session.confirm_read(call_id)
        self.ledger.received(value, self.ledger.round(), call=call_id)
