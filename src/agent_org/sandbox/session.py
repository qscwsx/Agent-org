'''在不可变绑定内执行工具，协调审批、文件观测、进程归属和在途调用的准入。'''
from __future__ import annotations

import codecs
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
import sqlite3
from threading import Condition, Event, Thread
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from agent_org.harness import configuration as cfg
from .contracts import Operation, PermissionPolicy, PermissionProfile, SandboxError, SessionBinding
from .files import FileRead, SandboxFileError
from .operations import permission_for
from .processes import ProcessError, validate_start

if TYPE_CHECKING:
    from .manager import SandboxManager
    from .windows_security import SecurityContext


_UNSET = object()


def unbound_tool(
    name: str, arguments: dict[str, object], *, auth: str | None,
) -> dict[str, object]:
    """接收未挂载目标会话的工具调用，不允许凭传入的凭证选择其他会话。

    name 和 arguments 是目标工具和业务参数，auth 是该次凭证，可为 None。
    例如 unbound_tool('list_jobs', {}, auth=None) 返回沙箱的权限拒绝回执。
    """
    return SandboxError('PERMISSION_DENIED', '当前调用没有绑定沙箱会话').result()


def _text(args: Mapping[str, object], field: str, *, empty: bool = False) -> str:
    '''读取已校验的必填字符串。例如 _text(args,'command') 拒绝空脚本。'''
    value = args.get(field)
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise SandboxError('INVALID_ARGUMENT', f'{field} 须为有效字符串')
    return value


class SandboxSession:
    '''可信宿主取得的一代绑定。例如 session.invoke('read_file', {'path':'报价.md'}, cid)。

    批次开始时固定写入条件，读回执进入模型请求后以 confirm_read(cid) 登记整文件版本。
    '''

    def __init__(self, manager: SandboxManager, row: sqlite3.Row, binding: SessionBinding,
                 context: SecurityContext, shell: Path | None) -> None:
        '''由管理器在边界准备后装配。例如 manager.open_session(binding) 返回此对象。'''
        self.manager: SandboxManager = manager
        self.binding: SessionBinding = binding
        self.session_id: str = row['id']
        self.generation: int = row['generation']
        self.policy: PermissionPolicy = PermissionPolicy(binding)
        self.context: SecurityContext = context
        self.shell: Path | None = shell
        self._state: str = row['state']
        self._cv: Condition = Condition()
        self._active: int = 0
        self._cancel: Event = Event()
        self._front: Event = Event()
        self._approvals: set[Event] = set()
        self._pending_reads: dict[str, tuple[str, str | None]] = {}
        self.interrupt_agent: Callable[[], None] = lambda: None
        self.approval_wait: Callable[[], AbstractContextManager[None]] = nullcontext

    @property
    def paused(self) -> bool:
        '''查询暂停及停止派发状态。例如调度器据此放弃旧回合。'''
        with self._cv:
            return self._state != 'active'

    @property
    def closed(self) -> bool:
        '''查询是否已确认关闭。例如适配器更换绑定前检查旧会话。'''
        with self._cv:
            return self._state in ('closed', 'detached')

    def _set_state(self, state: str, *, user_paused: bool | None = None) -> None:
        '''在控制临界区持久更新后才发布状态。例如 _set_state('paused')。'''
        with self._cv:
            self.manager.journal.state(self.session_id, state, user_paused=user_paused)
            self._state = state
            self._cv.notify_all()

    @contextmanager
    def dispatch_scope(self) -> Iterator[None]:
        '''登记已准入的回合或调用。例如 with session.dispatch_scope(): 可执行一个模型回合。'''
        with self._cv:
            if self._state != 'active':
                raise SandboxError('SESSION_INACTIVE', '该代绑定已暂停或关闭')
            self._active += 1
        try:
            yield
        finally:
            with self._cv:
                self._active -= 1
                self._cv.notify_all()

    @contextmanager
    def admission(self, auth: str | None) -> Iterator[None]:
        '''核对执行凭证并占用本代准入。例如 with session.admission(auth): 读取写入条件。'''
        self.manager.require_session(auth, self)
        with self.dispatch_scope():
            yield

    def interrupt_wait(self) -> None:
        '''仅解除当前等待。例如用户补充要求时调用，已启动的命令继续运行。'''
        with self._cv:
            self._front.set()
            self._front = Event()
        self.manager.runtime.wake()

    def _stop_admission(self, state: str, *, user_paused: bool | None = None) -> None:
        '''阻止新派发后在锁外通知模型和作业。例如暂停只唤醒前台并取消旧审批。'''
        with self._cv:
            self._set_state(state, user_paused=user_paused)
            self._cancel.set()
            self._front.set()
            for cancel in self._approvals:
                cancel.set()
        self.manager.runtime.wake()
        self.interrupt_agent()

    def _drain(self) -> bool:
        '''有限等待在途步骤退出。例如写盘尚在进行时保持暂停中。'''
        with self._cv:
            return self._cv.wait_for(lambda: not self._active, cfg.SESSION_DRAIN_TIMEOUT_SECONDS)

    def pause(self) -> str:
        '''用户主动暂停，等待在途步骤实际退出。例如 pause() 返回 paused 后才能重绑。'''
        with self.manager.control(self.binding.agent_id):
            if self._state not in ('active', 'pausing', 'paused'):
                raise SandboxError('SESSION_INACTIVE', '此状态不能暂停')
            self._stop_admission('pausing', user_paused=True)
            if self._drain():
                self._set_state('paused')
            return self._state

    def resume(self) -> None:
        '''用户主动恢复已核实的暂停绑定。例如 session.resume() 后可以开始新的工具批次。'''
        with self.manager.control(self.binding.agent_id), self._cv:
            if self._state != 'paused' or self.manager.journal.binding(self.session_id)['state'] != 'paused':
                raise SandboxError('RESUME_NOT_ALLOWED', '只有已确认暂停的有效绑定才能恢复')
            self.manager.check_boundary(self)
            self._cancel = Event()
            self._front = Event()
            self._set_state('active', user_paused=False)

    def close(self) -> str:
        '''关闭此代会话。例如重复 close() 仍返回 closed。'''
        if self.closed:
            return 'closed'
        return self.manager.close_session(self.session_id)

    def describe(self) -> dict[str, object]:
        '''返回宿主可查询的绑定事实。例如只将 model_description 一项附入模型上下文。'''
        return self.manager.describe_session(self.session_id)

    def receipt(self, call_id: str) -> dict[str, object] | None:
        '''仅查已登记的原调用。例如中断后的续聊用 receipt(cid) 补齐回执。'''
        journal = self.manager.journal
        result = journal.receipt(self.session_id, call_id)
        if result is not None and result.get('status') == 'state_unknown':
            file_result = self.manager.files.receipt(self.session_id, call_id)
            if file_result is not None:
                # 只采用文件后端自身的提交证据。状态未知时保留原意图，留待核实。
                if file_result.get('success'):
                    journal.finish(self.session_id, call_id, file_result)
                return file_result
            jid = result.get('job_id')
            if isinstance(jid, str):
                try:
                    status = self.get_status(jid)
                except ProcessError:
                    return result
                return {**status, 'wake_reason': 'reconciled'}
        return result

    def get_status(self, job_id: str) -> dict[str, object]:
        '''可信接收者核对本代作业。例如续聊时与原回执分别展示当前状态。'''
        try:
            return self.manager.runtime.get_status(self.session_id, self.generation, job_id)
        except ProcessError:
            historical = self.manager.journal.terminal(self.session_id, job_id)
            if historical is not None:
                return historical
            raise

    def subscribe_events(self, callback: Callable[[dict[str, object]], None]) -> Callable[[], None]:
        '''订阅本代事件。例如 unsubscribe = session.subscribe_events(on_event)。'''
        return self.manager.runtime.subscribe_events(self.session_id, self.generation, callback)

    def historical_status(self, session_id: str, internal_job_id: str) -> dict[str, object] | None:
        '''核对同事项、同 Agent 的历史终态。例如续聊可展示关闭旧代前已确认的超时。'''
        row = self.manager.journal.binding(session_id)
        old = json.loads(row['spec'])
        if (old['agent_id'], old['task_id'], old['project_id']) != (
            self.binding.agent_id, self.binding.task_id, self.binding.project_id,
        ):
            return None
        return self.manager.journal.terminal(session_id, internal_job_id)

    def _file_path(self, path: str) -> Path:
        '''基于宿主工作目录拼接，保留链接检查所需的原始路径组件。例如 _file_path('报价.md')。'''
        return cast(Path, self.binding.cwd) / path

    def freeze_write(self, path: str) -> str | None:
        '''批次派发前读取写条件。例如两个同批写入各自保留同一个旧版本。'''
        target = self._write_target(path)
        return self.manager.files.observations.get(self.session_id, target)

    def freeze_writes(self) -> Callable[[str], str | None]:
        """在准入后固定版本。工具选定操作后用 lookup(path) 核对实际目标。"""
        versions = self.manager.files.observations.snapshot(self.session_id)

        def lookup(path: str) -> str | None:
            return versions.get(self._write_target(path))

        return lookup

    def _write_target(self, path: str) -> str:
        if self.policy.check('fs.write') == 'deny':
            raise SandboxError('PERMISSION_DENIED', '该绑定禁止写入文件')
        self.manager.check_boundary(self)
        return self.manager.files.target_key(self.context, self._file_path(path))

    def confirm_read(self, call_id: str) -> None:
        '''仅确认真正送达的完整读取或缺失事实。例如部分页不会改变写入基线。'''
        with self._cv:
            item = self._pending_reads.pop(call_id, None)
            if item and self._state in ('active', 'pausing', 'paused'):
                self.manager.files.observations.record(self.session_id, *item)

    def _operation(self, name: str, fields: Mapping[str, object], cid: str) -> Operation:
        '''从宿主身份与业务参数生成不可变审批内容。例如脚本的读写集合均为未知。'''
        op = permission_for(name)
        if op is None:
            raise SandboxError('UNSUPPORTED_CAPABILITY', '该会话没有此操作')
        if self.policy.check(op) == 'deny':
            raise SandboxError('PERMISSION_DENIED', '宿主绑定的操作策略禁止此调用')
        cwd = cast(Path, self.binding.cwd)
        target = command = key = None
        reads = writes = None
        if op.startswith('fs.'):
            key = self.manager.files.target_key(self.context, self._file_path(_text(fields, 'path')))
            target = self.manager.files.display_path(key)
            if (op == 'fs.write' and self.binding.profile_id == PermissionProfile.WORKSPACE_WRITE
                    and not Path(target).is_relative_to(self.context.workspace)):
                raise SandboxError('TARGET_OUTSIDE_WORKSPACE', '目标超出此次授权的可写工作区')
            reads, writes = (target,), (target,) if op == 'fs.write' else ()
        elif name == 'powershell':
            command = _text(fields, 'command')
            validate_start(command, fields.get('yield_time_ms'), fields.get('timeout_ms'),
                           fields.get('no_change_timeout_seconds'))
            if fields.get('cwd') is not None:
                cwd = cwd / _text(fields, 'cwd')
            cwd = cwd.resolve(strict=True)
            if not cwd.is_dir():
                raise SandboxError('INVALID_CWD', '工作目录不是目录')
            target = str(cwd)
        elif 'job_id' in fields:
            target = _text(fields, 'job_id')
        elif name == 'wait_job':
            ids = fields.get('job_ids')
            if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
                raise SandboxError('INVALID_ARGUMENT', '等待需要本次会话的作业编号')
            target = ','.join(ids)
        return Operation(
            self.binding.project_id, self.binding.task_id, self.binding.agent_id,
            self.session_id, self.generation, cid, op, self.binding.profile_id, cwd,
            str(fields.get('purpose') or ''), target, command, self.shell, reads, writes, key,
            cast(str | None, fields.get('interaction_id')),
            _text(fields, 'input', empty=True) if name == 'write_stdin' else None,
            action=name,
        )

    def _approve(self, request: Operation) -> str:
        '''在公共锁外询问宿主。例如缺少回调时返回 APPROVAL_UNAVAILABLE。

        超时仅结束本次审批等待，迟到的同意不能执行。回调真正退出前，继续计入在途操作。
        '''
        if self.policy.check(request.operation) != 'ask':
            return 'allow'
        port = self.manager.approval
        if port is None:
            raise SandboxError('APPROVAL_UNAVAILABLE', '此操作需审批，当前没有答复渠道')
        cancel = Event()
        answer: list[str] = []

        def receive() -> None:
            '''接收本次请求的唯一决定，在退出时唤醒等待者与暂停操作。'''
            value = 'unavailable'
            try:
                value = port.decide(request, cancel)
            except Exception:
                value = 'unavailable'
            finally:
                with self._cv:
                    answer.append(value)
                    self._approvals.discard(cancel)
                    self._active -= 1
                    self._cv.notify_all()

        with self._cv:
            if self._cancel.is_set():
                raise SandboxError('APPROVAL_CANCELLED', '绑定停止了审批准入')
            self._active += 1
            self._approvals.add(cancel)
            try:
                Thread(target=receive, name='sandbox-approval', daemon=True).start()
            except BaseException:
                self._approvals.discard(cancel)
                self._active -= 1
                raise
        with self.approval_wait(), self._cv:
            if not self._cv.wait_for(lambda: bool(answer) or cancel.is_set(), cfg.APPROVAL_TIMEOUT_SECONDS):
                cancel.set()
                raise SandboxError('APPROVAL_TIMEOUT', '本次审批等待已到期')
            decision = 'cancelled' if cancel.is_set() else answer[0]
        if decision != 'approve_once':
            code = {'cancelled': 'APPROVAL_CANCELLED', 'reject': 'APPROVAL_REJECTED'}
            raise SandboxError(code.get(decision, 'APPROVAL_UNAVAILABLE'), '本次操作未获放行')
        return decision

    def _read_text(self, request: Operation, args: Mapping[str, object]) -> dict[str, object]:
        '''返回 UTF-8 文本和实际字节游标。切在字符中间的页从下一次偏移续读。'''
        size = args.get('max_bytes')
        if size is None:
            size = cfg.FILE_READ_PAGE_BYTES
        offset = args.get('offset', 0)
        if (type(size) is not int or not 0 < size <= cfg.FILE_READ_MAX_BYTES
                or type(offset) is not int or offset < 0):
            raise SandboxError('INVALID_ARGUMENT', '文件页大小或偏移超出允许范围')
        page = self.manager.files.read(
            self.context, self._file_path(_text(args, 'path')), size, offset=offset,
        )
        if page.target_key != request.target_key:
            raise SandboxError('TARGET_CHANGED', '读取的对象位置与准入时不同，请重新发起请求')
        data = page.data or b''
        decoder = codecs.getincrementaldecoder('utf-8')()
        try:
            content = decoder.decode(data, final=offset + len(data) >= page.total_bytes)
        except UnicodeDecodeError as exc:
            raise SandboxError('INVALID_TEXT_ENCODING', '目标不是 UTF-8 文本或偏移未对齐') from exc
        end = offset + len(data) - len(decoder.getstate()[0])
        if data and end == offset:
            raise SandboxError('PAGE_TOO_SMALL', '请增大 max_bytes 以容纳下一个 UTF-8 字符')
        if page.complete or page.data is None:
            with self._cv:
                observed = (page.target_key, page.version)
                if self._pending_reads.setdefault(request.call_id, observed) != observed:
                    raise SandboxError('REQUEST_CONFLICT', '此调用标识已关联另一份待读文件回执')
        return {
            'exists': page.data is not None, 'content': content, 'complete': page.complete,
            'offset': offset, 'next_offset': end if end < page.total_bytes else None,
            'total_bytes': page.total_bytes,
        }

    def read_screenshot(self, path: Path, limit: int) -> bytes:
        '''兼容宿主持有绑定的读取入口。例如 read_image(..., reader=session.read_screenshot)。'''
        return self.read_image_bytes(path, limit, auth=self.session_id)

    def read_image_bytes(self, path: Path, limit: int, *, auth: str | None) -> bytes:
        '''按调用凭证读取有界截图。例如 session.read_image_bytes(path, limit, auth=sid)。'''
        try:
            with self.admission(auth):
                self.manager.check_boundary(self)
                op = self._operation('read_file', {'path': str(path)}, uuid4().hex)
                self._approve(op)
                self.manager.check_boundary(self)
                if self._cancel.is_set():
                    raise SandboxError('SESSION_INACTIVE', '截图读取已取消')
                page: FileRead = self.manager.files.read(self.context, path, limit)
                if page.target_key != op.target_key:
                    raise SandboxError('TARGET_CHANGED', '截图目标在授权后发生变化')
        except (SandboxError, SandboxFileError) as exc:
            raise PermissionError('截图读取未获授权') from exc
        if page.data is None:
            raise FileNotFoundError('截图不存在')
        if not page.complete:
            raise ValueError('截图超过大小上限')
        return page.data

    def invoke(
        self, tool_name: str, arguments: Mapping[str, object], call_id: str, *,
        condition: str | None | object = _UNSET, delivered_no_output: Mapping[str, int] | None = None,
        cursors: Mapping[str, int] | None = None,
    ) -> dict[str, object]:
        '''对可信调用编号执行一次。示例：invoke('write_file', args, cid, condition=version)。

        审批后再次核实代次并持久登记副作用。并发或恢复时的重复调用读取原回执。
        只读文件正文不写入宿主操作账本，观测随模型真实投递确认。
        '''
        return self.execute(
            tool_name, arguments, call_id, auth=self.session_id, condition=condition,
            delivered_no_output=delivered_no_output, cursors=cursors,
        )

    def execute(
        self, action: str, arguments: Mapping[str, object], call_id: str, *, auth: str | None = None,
        condition: str | None | object = _UNSET,
        delivered_no_output: Mapping[str, int] | None = None,
        cursors: Mapping[str, int] | None = None,
    ) -> dict[str, object]:
        '''按凭证准入后执行实际动作。例如 execute('list_jobs', {}, cid, auth=sid) 返回作业页。'''
        try:
            with self.admission(auth):
                return self._invoke(action, arguments, call_id, condition, delivered_no_output, cursors)
        except SandboxError as exc:
            return exc.result()

    def _invoke(
        self, tool_name: str, arguments: Mapping[str, object], call_id: str,
        condition: object, delivered_no_output: Mapping[str, int] | None,
        cursors: Mapping[str, int] | None,
    ) -> dict[str, object]:
        '''在同一个在途作用域内结算成功及失败，避免暂停与原回执的持久化交错。'''
        journal = self.manager.journal
        recorded = admitted = False
        job_id: str | None = None
        try:
            self.manager.check_boundary(self)
            if not isinstance(call_id, str) or not call_id.strip():
                raise SandboxError('INVALID_ARGUMENT', '缺少宿主分配的调用标识')
            with self._cv:
                front = self._front
            args = dict(arguments)
            op = self._operation(tool_name, args, call_id)
            if tool_name == 'write_file' and condition is _UNSET:
                condition = self.freeze_write(_text(args, 'path'))
            if tool_name not in ('read_file', 'read_job_output', 'list_jobs'):
                recorded = journal.prepare_call(self.session_id, call_id, tool_name,
                                                args, op.target_key or op.target)
                if not recorded:
                    return cast(dict[str, object], self.receipt(call_id))
            decision = self._approve(op)
            with self._cv:
                if self._state != 'active':
                    raise SandboxError('SESSION_INACTIVE', '审批或排队期间绑定已暂停或关闭')
                self.manager.check_boundary(self)
                if recorded:
                    job_id = uuid4().hex if tool_name == 'powershell' else None
                    journal.admit(self.session_id, call_id, decision, job_id)
                    admitted = True
            result = self._execute(tool_name, args, op, job_id, condition, front,
                                   delivered_no_output, cursors)
            result.setdefault('success', not (
                tool_name == 'powershell' and result.get('status') in ('failed', 'state_unknown')
            ))
            if recorded:
                # 续聊只需作业事实和有界输出，不在调用账本重复持久化原始脚本。
                receipt = {k: v for k, v in result.items() if k not in ('command', 'cwd')}
                if isinstance(result.get('jobs'), list):
                    receipt['jobs'] = [
                        {k: v for k, v in item.items() if k not in ('command', 'cwd')}
                        for item in result['jobs']
                    ]
                journal.finish(self.session_id, call_id, receipt)
                if job_id and result.get('process_group_exited') and result.get('status') in (
                    'succeeded', 'failed', 'cancelled', 'timed_out',
                ):
                    journal.confirm_exit(self.session_id, job_id, result)
            return result
        except sqlite3.Error:
            # 意图保存前拒绝派发；外部动作与回执不能同事务时保留原调用号供核实。
            message = '执行后的状态尚待核实' if admitted else '宿主未能持久登记该调用'
            result = SandboxError('EXECUTION_STATE_UNKNOWN' if admitted else 'STORAGE_UNAVAILABLE',
                                  message).result()
            result['status'] = 'state_unknown' if admitted else 'not_started'
            if admitted and job_id:
                result['job_id'] = job_id
            return result
        except (SandboxError, SandboxFileError, ProcessError, OSError, ValueError, KeyError) as exc:
            code = getattr(exc, 'code', None)
            if not code:
                code = 'INVALID_ARGUMENT' if isinstance(exc, (ValueError, KeyError)) else 'ACCESS_FAILED'
            # 操作系统异常可能包含宿主私有路径，不把异常堆栈作为工具结果。
            message = str(exc) if hasattr(exc, 'code') else '请核对参数、访问权限及工作目录'
            result = SandboxError(code, message).result()
            if recorded:
                if admitted and job_id and isinstance(exc, (ProcessError, KeyError)):
                    # 原生命令若可能已启动，会返回 state_unknown 并保留名额。这里是准入拒绝。
                    journal.release_job(self.session_id, job_id)
                journal.finish(self.session_id, call_id, result)
            return result

    def _execute(
        self, name: str, args: dict[str, object], op: Operation, job_id: str | None,
        condition: str | None | object, front: Event, delivered: Mapping[str, int] | None,
        cursors: Mapping[str, int] | None,
    ) -> dict[str, object]:
        '''按已准入的操作调用后端。例如 wait_job 只解除自己的订阅，不改变进程硬期限。'''
        runtime = self.manager.runtime
        owner = (self.session_id, self.generation)
        if name == 'read_file':
            return self._read_text(op, args)
        if name == 'write_file':
            self.manager.files.write(
                self.context, self._file_path(_text(args, 'path')),
                _text(args, 'content', empty=True).encode(), cast(str | None, condition),
                op.call_id, self._cancel, expected_target_key=op.target_key,
            )
            return {'status': 'written'}
        if name == 'powershell':
            return runtime.run(
                self.session_id, self.binding.agent_id, self.generation, op.call_id,
                cast(str, job_id), cast(Path, self.shell), self.context.token, op.cwd,
                cast(str, op.command), args['yield_time_ms'], args['timeout_ms'],
                args.get('no_change_timeout_seconds'), front,
            )
        if name == 'list_jobs':
            return {'jobs': runtime.list_jobs(*owner)}
        if name == 'wait_job':
            duration = args.get('wait_timeout_ms')
            return runtime.wait(*owner, args['job_ids'], args['wait_mode'],
                                cfg.JOB_DEFAULT_WAIT_MS if duration is None else duration, front,
                                delivered, cursors)
        jid = _text(args, 'job_id')
        if name == 'read_job_output':
            return runtime.read_output(*owner, jid, args.get('cursor', 0))
        if name == 'cancel_job':
            return runtime.cancel(*owner, jid)
        if name == 'write_stdin':
            return runtime.write_stdin(*owner, jid, _text(args, 'input', empty=True),
                                       args.get('interaction_id'))
        raise SandboxError('UNSUPPORTED_CAPABILITY', '该会话没有此操作')
