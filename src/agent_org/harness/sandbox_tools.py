"""为指定沙箱会话准备调用入口，转换作业短编号并保留调用归属。"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
import json
from pathlib import Path
from threading import Lock, get_ident
from typing import TYPE_CHECKING, TypeAlias
from weakref import WeakValueDictionary

from agent_org.sandbox.contracts import SandboxError

from . import configuration as cfg
from .context.messages import ToolCall, ToolMessage
from .sandbox_delivery import (
    DeliveryLedger, original_result, quiet_generation, result_digest, result_pages,
)
from .sandbox_scheduler import scheduler_for
from .capabilities.tools.batch import BoundCall, BoundTarget, CredentialHook
from .capabilities.tools.contracts import ToolSpec

if TYPE_CHECKING:
    from agent_org.sandbox import SandboxSession
    from .agent_loop.loop import AgentLoop
    from .capabilities.tools.snapshot import ToolSnapshot
    from .capabilities.tools.builtin.common.view_image import ScreenshotReader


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
_Condition: TypeAlias = str | None | Callable[[str], str | None]


def _needs_binding(spec: ToolSpec) -> bool:
    """只用已注册定义的内部标记匹配，名称和模型参数不能申请凭证。"""
    return (getattr(spec.function, 'requires_sandbox', False)
            or getattr(spec.function, 'uses_binding_reader', False))


@contextmanager
def sandbox_binding(
    session: SandboxSession, specs: Sequence[ToolSpec],
) -> Iterator[CredentialHook]:
    """为独立调用方接入指定的 session。specs 是调用方实际装配的定义。

    进入时独占本代的短编号和通知资源，退出时释放，session 仍由调用方关闭。
    已关闭或已挂载的会话会抛出 ValueError。凭证须在执行时逐次传入。
    例如 with sandbox_binding(session, snap.specs) as binding 取得入口，
    adapter.execute_tool_calls([call], binding=binding, auth=sid) 返回一条回执。
    """
    bound = SandboxTools(session)
    try:
        yield bound.install(specs)
    finally:
        bound.close()


class SandboxTools:
    """为 session 持有一代作业、回执和调用入口，例如 tools = SandboxTools(session)。

    先调用 install() 安装入口，最后通过 close() 释放订阅。独立使用时可直接
    进入 sandbox_binding(session, specs) 让上下文管理该生命周期。
    """

    def __init__(self, session: SandboxSession) -> None:
        '''连接既有绑定的持久短编号表和调度队列。示例：SandboxTools(session)。'''
        self.session = session
        self.agent_id = session.binding.agent_id
        self.ledger = DeliveryLedger(
            session.manager.state_directory, self.agent_id, session.session_id, session.generation,
            project=session.binding.project_id, task=session.binding.task_id,
        )
        self.scheduler = scheduler_for(session.manager.state_directory)
        self._resources = ExitStack()
        self._lock = Lock()
        self._candidates: set[str] = self.ledger.active_jobs()
        self._loop: AgentLoop | None = None
        self._users: int = 0
        self._remove_hook: Callable[[], None] | None = None
        self._closing: bool = False
        self.detached = False
        self._owner_key = (session.manager.state_directory.resolve(), session.session_id)
        self._builtins: frozenset[str] = frozenset()

    def _release_owner(self) -> None:
        '''解除本次绑定的会话回调。示例：安装回滚或关闭后释放这一代的占用。'''
        with _owner_lock:
            if _owners.get(self._owner_key) is self:
                del _owners[self._owner_key]
            if self.session.interrupt_agent == self.interrupt_agent:
                self.session.interrupt_agent = lambda: None
                self.session.approval_wait = nullcontext

    def install(
        self,
        specs: Sequence[ToolSpec],
        *,
        register: Callable[[CredentialHook], Callable[[], None]] | None = None,
    ) -> CredentialHook:
        """按 specs 的可信标记准备入口，安装中断与事件订阅，返回后端处理器。

        关键字 register 默认不注册，宿主传入作用域的安装方法，失败时回滚订阅。
        例如 hook = bound.install(snapshot.specs)。同一代只允许一个持有者。
        使用者须在最后一次调用后通过 close() 释放资源。
        """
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
            tool_ids = frozenset(spec.id for spec in specs if _needs_binding(spec))
            self._builtins = frozenset(
                spec.name for spec in specs if getattr(spec.function, 'builtin_sandbox', False)
            )
            if operations['command.control'] == 'allow':
                preparing.callback(self.session.subscribe_events(self.event))
            self.session.interrupt_agent = self.interrupt_agent
            self.session.approval_wait = lambda: self.scheduler.waiting('WAITING_APPROVAL')
            # Worker 可能在挂载后登记私有工具。独立调用方只允许指定目录。
            hook = CredentialHook(
                tool_ids, self.before_tool_batch,
                accepts=_needs_binding if register is not None else None,
            )
            if register is not None:
                self._remove_hook = register(hook)
                preparing.callback(self._detach_hook)
            self._resources = preparing.pop_all()
        return hook

    def description(self) -> dict[str, object]:
        """读取环境说明，已关闭的对象不再访问宿主句柄。"""
        if self.session.closed or self._closing:
            return {'operations': {}, 'model_description': '本次 Windows 沙箱工具挂载已关闭。'}
        return self.session.describe()

    def credentials(
        self, calls: Sequence[ToolCall], snapshot: ToolSnapshot,
    ) -> dict[str, str]:
        """由可信回合入口为本次沙箱调用提供凭证。例如 bound.credentials(calls, snap)。

        calls 为已解析的调用序列，snapshot 是原发布定义。仅依赖可信标记，不能仅凭
        同名函数取得内部凭证。返回值按调用 ID 索引，严禁写入模型参数或历史。
        """
        targets = {spec.name for spec in snapshot.specs if _needs_binding(spec)}
        return {call.id: self.session.session_id for call in calls if call.name in targets}

    def model_description(self, specs: Sequence[ToolSpec]) -> str:
        """按实际定义列出本步工具，权限由沙箱按操作描述，不根据工具名推断。"""
        text = str(self.description()['model_description'])
        visible = {spec.name for spec in specs if _needs_binding(spec)}
        if self._builtins and self._builtins <= visible:
            return text
        return text + '本轮发布的本机工具为' + ('、'.join(sorted(visible)) or '无') + '。'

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
            candidates = self._candidates.copy()
        if not candidates:
            return ()
        return tuple(sorted(candidates & self.ledger.active_jobs()))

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
        """卸载本接入方的回调与订阅，沙箱会话由其创建者管理。"""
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
        entries: Mapping[str, Callable],
    ) -> dict[str, _Condition | SandboxError]:
        '''在批次派发前固定修改条件。示例：两次覆盖同一文件均使用同一份旧版本。'''
        fixed: dict[str, _Condition | SandboxError] = {}
        lookup: Callable[[str], str | None] | None = None
        for call in calls:
            function = entries[call.id]
            if getattr(function, 'uses_binding_reader', False):
                continue
            builtin = getattr(function, 'builtin_sandbox', False)
            if builtin and call.name != 'write_file':
                continue
            try:
                with self.session.admission(auth.get(call.id)):
                    if builtin:
                        if not isinstance(call.arguments, dict):
                            raise SandboxError('INVALID_ARGUMENT', '写入参数须为对象')
                        fixed[call.id] = self.session.freeze_write(call.arguments['path'])
                    else:
                        # 自定义工具可能转换或计算路径，执行前只能固定本代版本集合。
                        if lookup is None:
                            lookup = self.session.freeze_writes()
                        fixed[call.id] = lookup
            except SandboxError as exc:
                fixed[call.id] = exc
        return fixed

    def prepare_batch(
        self, calls: Sequence[ToolCall], auth: Mapping[str, str | None],
        entries: Mapping[str, Callable],
    ) -> BoundCall:
        """准备本批写条件和静默进度，按原调用号从 entries 选取实际入口。"""
        fixed = self.freeze(calls, auth, entries)
        quiet: dict[str, int] = {}

        def scope(call: ToolCall) -> AbstractContextManager[object]:
            '''仅为本地受保护工具提供调用元数据，例如第三方 MCP 继续独立派发。'''
            reader = getattr(entries[call.id], 'uses_binding_reader', False)
            return self.dispatch(call, fixed.get(call.id), quiet, reader=reader)

        return scope

    @contextmanager
    def before_tool_batch(
        self, calls: Sequence[ToolCall], auth: Mapping[str, str | None],
        entries: Mapping[str, Callable],
    ) -> Iterator[BoundCall]:
        """在同一代内固定 calls 的写入条件，按调用号从 auth 取凭证。

        entries 按调用号提供发布时的函数。调用示例见 sandbox_binding。
        """
        with self._using_binding():
            yield self.prepare_batch(calls, auth, entries)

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
        self, call: ToolCall, condition: _Condition | SandboxError, quiet_in_batch: dict[str, int],
        *, reader: bool,
    ) -> Iterator[BoundTarget | ScreenshotReader]:
        """为 call 提供限本次使用的入口，携带原调用号、写入条件和批内静默进度。

        例如 with bound.dispatch(call, condition, quiet, reader=True) as read 取得截图入口。
        业务扩展和函数变换重复转发时，共用原调用的操作次数。截图读取也只允许一次。
        """
        with self._using_binding():
            owner = get_ident()
            active = True
            used = False
            operation_digest: str | None = None
            resume = False

            def claim() -> None:
                """先占用本次调用，再访问后端。异常和拒绝都不能再次派发。"""
                nonlocal used
                if not active or get_ident() != owner:
                    raise RuntimeError('沙箱入口仅在本次同步调用内有效')
                if used:
                    raise RuntimeError('当前工具调用只支持一次沙箱操作')
                used = True

            def read(path: Path, limit: int, *, auth: str | None) -> bytes:
                claim()
                return self.read_screenshot(path, limit, auth=auth)

            def invoke(
                action: str, arguments: dict[str, object], *, auth: str | None,
            ) -> dict[str, object]:
                nonlocal operation_digest, resume
                claim()
                if isinstance(condition, SandboxError):
                    return condition.result()
                try:
                    # 作业编号和回执属于本代会话，使用前由沙箱核对本次凭证。
                    with self.session.admission(auth):
                        result, paused = self._invoke(
                            action, arguments, auth, call, condition, quiet_in_batch,
                        )
                        if paused is not None:
                            # 业务函数可能原地修改字典，交回之前先固定操作摘要。
                            operation_digest = result_digest(result)
                            resume = paused
                        return result
                except SandboxError as error:
                    return error.result()

            def complete(message: ToolMessage) -> None:
                """业务函数及扩展都完成后，只保存允许投递给模型的内容。"""
                if operation_digest is None:
                    return
                if not active or message.tool_call_id != call.id:
                    raise RuntimeError('回执与本次调用不匹配')
                content = message.content
                if isinstance(content, dict) and 'file_changes' in content:
                    content = {k: v for k, v in content.items() if k != 'file_changes'}
                self.ledger.result(
                    call.id, content, operation_digest=operation_digest, resume=resume,
                )

            try:
                if reader:
                    yield read
                else:
                    yield BoundTarget(invoke, complete)
            finally:
                active = False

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

    def _invoke(
        self, name: str, arguments: dict[str, object], auth: str | None, call: ToolCall,
        condition: _Condition, quiet_in_batch: dict[str, int],
    ) -> tuple[dict[str, object], bool | None]:
        """返回操作结果和中断标记。未进入沙箱操作账本时标记为 None。"""
        params = {key: value for key, value in arguments.items() if value is not None}
        if isinstance(call.arguments, dict) and 'purpose' in call.arguments:
            params['purpose'] = call.arguments['purpose']
        options: dict[str, object] = {}
        try:
            if name == 'write_file':
                path = params.get('path')
                if not isinstance(path, str):
                    raise SandboxError('INVALID_ARGUMENT', '写入目标须为路径字符串')
                if callable(condition):
                    options['condition'] = condition(path)
                else:
                    if not isinstance(call.arguments, dict) or call.arguments.get('path') != path:
                        raise SandboxError('TARGET_CHANGED', '写入目标与批次准备时不同')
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
            return {
                'success': False, 'error': {'code': 'UNKNOWN_REFERENCE', 'message': str(error)},
            }, None
        self.ledger.begin(call.id, call.name, name)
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
        return result, paused

    def recovered(self, call: ToolCall) -> ToolMessage:
        '''只为原调用补配对回执，核对已启动、未派发和结果待确认。示例：recovered(call)。'''
        row = self.ledger.find_call(call.id)
        if row is not None and row['tool'] != call.name:
            result = SandboxError('REQUEST_CONFLICT', '回执与原工具不匹配').result()
        elif (row is not None and row['business_digest'] is not None
              and row['result'] is not None):
            result = json.loads(row['result'])
            if result_digest(result) != row['business_digest']:
                result = {'success': False, 'status': 'result_unavailable', 'error': {
                    'code': 'RESULT_BODY_UNAVAILABLE', 'message': '业务回执与原记录不匹配。',
                }}
        elif row is None or row['session'] == self.session.session_id:
            raw = self.session.receipt(call.id)
            # 崩溃可能发生在执行后、工具过滤前。操作回执只能证明状态，不能代替业务正文。
            if raw is not None and raw.get('status') == 'state_unknown':
                result = {'success': False, 'status': 'state_unknown', 'error': {
                    'code': 'EXECUTION_STATE_UNKNOWN', 'message': '原操作结果待核实，请勿重复执行。',
                }}
            elif raw is not None or (row is not None and row['digest'] is not None):
                result = {'success': False, 'status': 'result_unavailable', 'error': {
                    'code': 'RESULT_BODY_UNAVAILABLE', 'message': '业务回执未保留，请先核实原操作。',
                }}
            else:
                result = {'success': False, 'status': 'not_started', 'error': {'code': 'NOT_DISPATCHED'}}
        else:
            result = {'success': False, 'status': 'state_unknown',
                      'error': {'code': 'PREVIOUS_BINDING_STATE_UNKNOWN'}}
        return ToolMessage(call.id, result)

    def confirm_result(self, call_id: str, value: object) -> None:
        '''由可信交付边界确认结果。示例：完整送达 result 后传入其 call_id 与正文。'''
        row = self.ledger.find_call(call_id)
        if (row is None or row['session'] != self.session.session_id
                or row['acknowledged'] or row['business_digest'] != result_digest(value)):
            return
        complete = original_result(row) and isinstance(value, dict)
        if complete and row['action'] == 'read_file':
            self.session.confirm_read(call_id)
        self.ledger.received(value if complete else {}, self.ledger.round(), call=call_id)
