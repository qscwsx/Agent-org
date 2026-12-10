'''向可信宿主提供 Windows 沙箱发现、绑定、描述、关闭，以及暂停后的重绑和重启恢复。'''
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
from threading import Condition, Lock, RLock
from typing import TYPE_CHECKING
from uuid import uuid4

from .contracts import ApprovalPort, PermissionPolicy, PermissionProfile, SandboxError, SessionBinding
from .files import FileBackend, SandboxFileError
from .journal import SandboxJournal
from .processes import ProcessRuntime
from .session import SandboxSession

if TYPE_CHECKING:
    from .windows_security import WorkspaceSecurity


_PROFILES = {
    PermissionProfile.READ_ONLY: ('只读', '禁止修改受管工作区，Windows 账户可读的文件仍可读取'),
    PermissionProfile.WORKSPACE_WRITE: ('工作区可写', '受管文件的写入范围为本次授权的工作区'),
    PermissionProfile.FULL_ACCESS: ('完全访问', '以宿主 Windows 账户现有权限读写和运行命令'),
}
_LABELS = {'allow': '允许', 'deny': '禁止', 'ask': '需逐次审批', 'unavailable': '不可用'}


class SandboxManager:
    '''管理同一宿主的所有 Worker。例如 manager = SandboxManager(private_dir)，
    session = manager.open_session(binding)，manager.close_session(session.session_id)。
    state_directory 由宿主指定，须与授权工作区分开。
    '''

    def __init__(
        self, state_directory: Path, *, approval: ApprovalPort | None = None,
        runtime: ProcessRuntime | None = None, shell_paths: Mapping[str, Path] | None = None,
    ) -> None:
        '''打开私有账本并核实未完成的绑定。例如 SandboxManager(private_dir, approval=desktop)。

        重启只恢复暂停的控制状态。命令、stdin 和已经准入的文件操作不会自动重做。
        '''
        self.state_directory: Path = state_directory.resolve()
        self.journal: SandboxJournal = SandboxJournal(self.state_directory)
        self.approval: ApprovalPort | None = approval
        self.runtime: ProcessRuntime = runtime if runtime is not None else ProcessRuntime()
        self._shell_paths: dict[str, Path] = dict(shell_paths or {})
        self._guard: RLock = RLock()
        self._binding_changes: Condition = Condition(self._guard)
        self._preparing: int = 0
        self._stopping: bool = False
        self._shutdown_lock: Lock = Lock()
        self._controls: dict[str, RLock] = {}
        self._sessions: dict[str, SandboxSession] = {}
        self._subscriptions: dict[str, Callable[[], None]] = {}
        self._unverified: set[str] = set()
        self._closed: bool = False
        self._backend_reason: str | None = None
        try:
            self.files: FileBackend = FileBackend(self.state_directory)
            if os.name != 'nt':
                self._backend_reason = '该后端需要 Windows 本机'
            else:
                try:
                    from .windows_security import WorkspaceSecurity
                    self.security: WorkspaceSecurity = WorkspaceSecurity(self.state_directory)
                except ImportError:
                    self._backend_reason = '缺少 Windows 安全接口依赖 pywin32'
            if self._backend_reason is None:
                self._recover()
        except BaseException:
            self.journal.close()
            raise

    @contextmanager
    def control(self, agent_id: str) -> Iterator[None]:
        '''串行同一 Agent 的控制请求。例如一个 Agent 重绑时，其他 Agent 仍可审批或工作。'''
        with self._guard:
            lock = self._controls.setdefault(agent_id, RLock())
        with lock:
            yield

    @contextmanager
    def _change(self, agent_id: str) -> Iterator[None]:
        '''把在途绑定纳入宿主关闭统计。例如打开新会话与 shutdown 同时到达只准入一方。'''
        with self._binding_changes:
            if self._closed or self._stopping:
                raise SandboxError('MANAGER_CLOSED', '该宿主已停止绑定准入')
            self._preparing += 1
        try:
            with self.control(agent_id):
                yield
        finally:
            with self._binding_changes:
                self._preparing -= 1
                self._binding_changes.notify_all()

    def _check_recovery_scope(self, workspace: Path, workspace_id: str | None = None) -> None:
        '''旧组退出待确认时，阻止复用其权限范围。例如另一个独立工作区可照常绑定。'''
        with self._guard:
            pending = tuple(self._unverified)
        for sid in pending:
            root = Path(json.loads(self.journal.binding(sid)['spec'])['workspace'])
            if root.is_relative_to(workspace) or workspace.is_relative_to(root):
                raise SandboxError('CLEANUP_PENDING', '该工作区的上一进程组退出待核实')
            if workspace_id is not None and workspace_id == self.journal.workspace_id(sid):
                raise SandboxError('CLEANUP_PENDING', '该工作区原权限仍有待核实的进程组')

    def check_boundary(self, session: SandboxSession) -> None:
        '''核实本代引用与同资源未完成的回收。例如审批返回时再次调用。'''
        self._check_recovery_scope(session.context.workspace, session.context.workspace_id)
        self.security.check(session.context)

    def list_backends(self) -> list[dict[str, object]]:
        '''列举已注册后端。例如不可用的 Windows 后端也带名称、说明和原因。'''
        return [{
            'backend_id': 'windows-native', 'name': 'Windows 本机沙箱',
            'description': '在运行服务的 Windows 机器上处理文件和运行 PowerShell 命令。',
            'available': self._backend_reason is None, 'reason': self._backend_reason,
        }]

    def list_profiles(self, backend_id: str) -> list[dict[str, object]]:
        '''返回模式与本机探测结果。例如 list_profiles('windows-native') 列出三种模式。'''
        self._check_backend(backend_id, require_available=False)
        restricted_reason = self._backend_reason
        if restricted_reason is None:
            try:
                self.security.probe_restricted()
            except (SandboxFileError, OSError) as exc:
                restricted_reason = str(exc)
        result = []
        for profile, (name, scope) in _PROFILES.items():
            reason = self._backend_reason if profile == PermissionProfile.FULL_ACCESS else restricted_reason
            result.append({
                'profile_id': profile.value, 'name': name, 'scope': scope,
                'limits': '受 Windows 账户权限约束，未隔离工作区外读取',
                'status': 'unavailable' if reason else (
                    'available' if profile == PermissionProfile.FULL_ACCESS else 'verify_at_binding'),
                'reason': reason,
            })
        return result

    def _check_backend(self, backend_id: str, *, require_available: bool = True) -> None:
        '''检查宿主选择。例如未知标识报告 BACKEND_NOT_FOUND。'''
        if backend_id != 'windows-native':
            raise SandboxError('BACKEND_NOT_FOUND', '没有注册此沙箱后端')
        if require_available and self._backend_reason:
            raise SandboxError('BACKEND_UNAVAILABLE', self._backend_reason)
        if self._closed:
            raise SandboxError('MANAGER_CLOSED', '该宿主已退出')

    def _shell(self, binding: SessionBinding) -> Path | None:
        '''从宿主选择解析准确的命令执行器。例如 7 缺失时上报该版本不可用。'''
        if PermissionPolicy(binding).check('command.run') == 'deny':
            return None
        name = 'pwsh.exe' if binding.powershell == '7' else 'powershell.exe'
        selected = self._shell_paths.get(binding.powershell)
        if selected is None:
            if binding.powershell == '5.1':
                from win32api import GetSystemDirectory
                selected = Path(GetSystemDirectory()) / 'WindowsPowerShell' / 'v1.0' / name
            else:
                # Windows 的常规可执行文件查找还会考虑当前工作目录。这里只采用宿主
                # PATH 中的绝对安装目录，并在下方核对它不属于任何受管工作区。
                paths = (Path(entry.strip('"')) for entry in os.get_exec_path())
                selected = next((p / name for p in paths if p.is_absolute() and (p / name).is_file()),
                                None)
        if selected is None or not selected.is_absolute() or not selected.is_file():
            raise SandboxError('EXECUTOR_UNAVAILABLE', f'未找到宿主选定的 {name}')
        resolved = selected.resolve(strict=True)
        managed = [Path(json.loads(row['spec'])['workspace']) for row in self.journal.bindings()
                   if row['state'] != 'failed']
        assets = [resolved, selected]
        if self.runtime.host_assembly is not None:
            assets.append(self.runtime.host_assembly)
        if any(asset.is_relative_to(root) for root in managed for asset in assets):
            raise SandboxError('EXECUTOR_UNTRUSTED', '命令执行器必须部署在受管工作区以外')
        return resolved

    def open_session(self, binding: SessionBinding, *, request_id: str | None = None) -> SandboxSession:
        '''建立新的显式绑定。例如 open_session(binding, request_id=dispatch_id) 可对账重试。'''
        self._check_backend(binding.backend_id)
        with self._change(binding.agent_id):
            self._check_recovery_scope(binding.workspace)
            row = self.journal.plan(binding, request_id or uuid4().hex, None)
            return self._establish(row, recovery=False)

    def rebind_session(
        self, session_id: str, binding: SessionBinding, *, request_id: str,
    ) -> SandboxSession:
        '''仅在用户主动暂停后变更权限。例如 rebind_session(old, new, request_id=change_id)。

        在释放旧授权前保存新选择。新绑定仍暂停，重复请求返回同一代绑定。
        '''
        self._check_backend(binding.backend_id)
        old = self.journal.binding(session_id)
        old_spec = json.loads(old['spec'])
        if (binding.project_id, binding.task_id, binding.agent_id) != (
            old_spec['project_id'], old_spec['task_id'], old['agent'],
        ):
            raise SandboxError('OWNER_MISMATCH', '权限变更必须属于同一事项和 Agent')
        with self._change(binding.agent_id):
            row = self.journal.plan(binding, request_id, session_id)
            if self.close_session(session_id) != 'closed':
                raise SandboxError('CLEANUP_PENDING', '旧进程组或授权尚待清理')
            return self._establish(row, recovery=False)

    def _establish(self, row: sqlite3.Row, *, recovery: bool) -> SandboxSession:
        '''核实授权和实际命令执行器后发布会话。例如重启后只建立暂停状态的绑定。'''
        sid = row['id']
        if sid in self._sessions and row['state'] in ('active', 'paused', 'pausing'):
            return self._sessions[sid]
        if row['state'] not in ('preparing', 'active', 'paused', 'pausing'):
            raise SandboxError('BINDING_UNAVAILABLE', row['reason'] or '此代绑定不可用')
        binding = SessionBinding(**json.loads(row['spec']))
        probe_started = False
        try:
            assets = [s.shell for s in self._sessions.values() if s.shell is not None]
            if self.runtime.host_assembly is not None:
                assets.append(self.runtime.host_assembly)
            if any(asset.is_relative_to(binding.workspace) for asset in assets):
                raise SandboxError('UNSAFE_WORKSPACE', '该目录包含仍在使用的宿主执行器')
            shell = self._shell(binding)
            self.journal.pin_executor(sid, shell, self.runtime.host_assembly if shell else None,
                                      bool(shell and self.runtime.explicit_interactions))
            if not binding.cwd or not binding.cwd.is_dir():
                raise SandboxError('INVALID_CWD', '绑定的工作目录不存在')
            context = self.security.acquire(sid, binding.workspace, binding.profile_id.value)
            self._check_recovery_scope(context.workspace, context.workspace_id)
            if (context.token is None) != (binding.profile_id == PermissionProfile.FULL_ACCESS):
                raise SandboxError('TOKEN_UNAVAILABLE', '无法核实该模式要求的进程令牌')
            if PermissionPolicy(binding).check('fs.write') != 'deny':
                self.files.probe_write(context)
            if shell is not None:
                probe_started = True
                self.runtime.probe(shell, context.token, binding.cwd.resolve(strict=True),
                                   probe_id='probe-' + sid)
            session = SandboxSession(self, row, binding, context, shell)
            self._subscriptions[sid] = session.subscribe_events(self._on_job_event)
            state = 'paused' if recovery or row['previous'] else 'active'
            session._set_state(state)
            with self._guard:
                self._sessions[sid] = session
            return session
        except Exception as exc:
            if cancel := self._subscriptions.pop(sid, None):
                cancel()
            if probe_started and not self.runtime.recover_job('probe-' + sid):
                with self._guard:
                    self._unverified.add(sid)
                self.journal.state(sid, 'cleanup_pending', reason='探针进程组退出待核实')
                raise SandboxError('CLEANUP_PENDING', '探针退出待核实，原授权保留供清理') from exc
            try:
                self.security.release(sid)
            except (SandboxFileError, OSError) as cleanup:
                self.journal.state(sid, 'cleanup_pending', reason=str(cleanup))
            else:
                state = 'paused' if recovery and row['state'] != 'preparing' else 'failed'
                self.journal.state(sid, state, reason=str(exc))
            raise

    def _on_job_event(self, event: dict[str, object]) -> None:
        '''只有已确认整组退出的终态才能归还持久名额。例如重复的退出事件不重复计数。'''
        if event['type'] in ('JOB_COMPLETED', 'JOB_FAILED', 'JOB_CANCELLED', 'JOB_TIMED_OUT'):
            if event['process_group_exited']:
                with self._guard:
                    if not self._closed:
                        self.journal.confirm_exit(str(event['session_id']), str(event['job_id']), event)

    def require_session(self, auth: str | None, expected: SandboxSession) -> None:
        '''验证凭证仍指向发起方绑定。例如 require_session(auth, bound) 拒绝跨 Agent 或旧代。'''
        with self._guard:
            if not isinstance(auth, str) or self._sessions.get(auth) is not expected:
                raise SandboxError('PERMISSION_DENIED', '此调用的沙箱凭证无效或已撤销')

    def session(self, session_id: str) -> SandboxSession:
        '''取回派工时保存的会话标识。例如 manager.session(saved_id).resume()。'''
        row = self.journal.binding(session_id)
        with self.control(row['agent']):
            if session_id not in self._sessions:
                raise SandboxError('BINDING_UNAVAILABLE', row['reason'] or '此会话尚无可用绑定')
            return self._sessions[session_id]

    def pause_session(self, session_id: str) -> str:
        '''记录用户主动暂停。例如恢复时执行器已变，用户仍可确认暂停并选择新绑定。'''
        row = self.journal.binding(session_id)
        with self.control(row['agent']):
            if session_id in self._sessions:
                return self._sessions[session_id].pause()
            if self.journal.binding(session_id)['state'] != 'paused':
                raise SandboxError('PAUSE_NOT_ALLOWED', '此绑定仍需核实或清理')
            self.journal.state(session_id, 'paused', user_paused=True, reason=row['reason'])
            return 'paused'

    def describe_session(self, session_id: str) -> dict[str, object]:
        '''描述该代实际可用能力。例如宿主用 operations 构造工具，模型只获得简短环境描述。'''
        row = self.journal.binding(session_id)
        spec = SessionBinding(**json.loads(row['spec']))
        policy = PermissionPolicy(spec)
        live = self._sessions.get(session_id)
        operations = dict(policy.operations)
        reason = row['reason']
        if live is not None and row['state'] in ('active', 'paused', 'pausing'):
            try:
                self.check_boundary(live)
            except SandboxError as exc:
                reason = str(exc)
                operations = dict.fromkeys(operations, 'unavailable')
        else:
            operations = dict.fromkeys(operations, 'unavailable')
        stdin = live is not None and operations['command.input'] not in ('deny', 'unavailable')
        commands = live is not None and operations['command.run'] not in ('deny', 'unavailable')
        interactions = bool(commands and self.runtime.explicit_interactions)
        scope = f'Windows 本机沙箱，{_PROFILES[spec.profile_id][0]}。{_PROFILES[spec.profile_id][1]}。'
        description = scope + (
            f'文件读取{_LABELS[operations["fs.read"]]}，文件写入{_LABELS[operations["fs.write"]]}。'
            f'PowerShell {_LABELS[operations["command.run"]]}。'
        )
        if commands:
            description += f'标准输入{_LABELS[operations["command.input"]]}。'
            description += f'作业查询与控制{_LABELS[operations["command.control"]]}。'
            description += '可接收后端的明确交互请求。' if interactions else '交互线索来自程序输出。'
        description += '已启用的工具仍受上述权限约束。'
        return {
            'session_id': session_id, 'agent_id': spec.agent_id, 'project_id': spec.project_id,
            'task_id': spec.task_id, 'backend_id': spec.backend_id, 'profile_id': spec.profile_id.value,
            'binding_generation': row['generation'], 'workspace': str(spec.workspace), 'cwd': str(spec.cwd),
            'state': row['state'], 'reason': reason, 'operations': operations,
            'shell': str(live.shell) if commands else None, 'stdin': stdin,
            'explicit_interactions': interactions, 'model_description': description, 'model_scope': scope,
            'scope': _PROFILES[spec.profile_id][1], 'user_paused': bool(row['user_paused']),
        }

    def describe_agent(self, agent_id: str) -> dict[str, object]:
        '''供宿主展示重绑状态。例如已关闭旧绑定而新绑定失败时，Agent 保持暂停且无有效绑定。'''
        with self.control(agent_id), self.journal.transaction() as db:
            row = db.execute('SELECT * FROM bindings WHERE agent=? ORDER BY generation DESC LIMIT 1',
                             (agent_id,)).fetchone()
            if row is None:
                raise SandboxError('AGENT_NOT_FOUND', '该 Agent 没有沙箱记录')
            state = row['state']
            active = state in ('paused', 'active') and row['id'] in self._sessions
            return {
                'agent_id': agent_id, 'state': 'paused' if row['user_paused'] and not active else state,
                'binding_state': state, 'session_id': row['id'] if active else None,
                'binding_generation': row['generation'], 'reason': row['reason'],
            }

    def _confirm_old_jobs(self, sid: str) -> bool:
        '''异常重启时用原命名 Job 核实退出。例如未知时保留该作业的持久名额。'''
        row = self.journal.binding(sid)
        spec = SessionBinding(**json.loads(row['spec']))
        confirmed = (PermissionPolicy(spec).check('command.run') == 'deny'
                     or row['state'] in ('closed', 'failed') or self.runtime.recover_job('probe-' + sid))
        for jid in self.journal.jobs(sid):
            if self.runtime.recover_job(jid):
                self.journal.confirm_exit(sid, jid, {'status': 'state_unknown',
                                                    'process_group_exited': True})
            else:
                confirmed = False
        return confirmed

    def close_session(self, session_id: str) -> str:
        '''停止准入、收回进程组、等待在途调用及释放授权。例如返回 closed 或 cleanup_pending。'''
        row = self.journal.binding(session_id)
        with self.control(row['agent']):
            if self.journal.binding(session_id)['state'] == 'closed':
                return 'closed'
            live = self._sessions.get(session_id)
            if live is not None:
                live._stop_admission('closing')
                stopped = self.runtime.close_session(session_id, live.generation)
                if not (live._drain() and stopped):
                    if not stopped:
                        with self._guard:
                            self._unverified.add(session_id)
                    live._set_state('cleanup_pending')
                    return 'cleanup_pending'
            self.journal.state(session_id, 'closing')
            if not self._confirm_old_jobs(session_id):
                with self._guard:
                    self._unverified.add(session_id)
                self.journal.state(session_id, 'cleanup_pending', reason='原进程组退出待核实')
                return 'cleanup_pending'
            try:
                self.security.release(session_id)
                self.files.clear_session(session_id)
            except (OSError, SandboxFileError) as exc:
                self.journal.state(session_id, 'cleanup_pending', reason=str(exc))
                return 'cleanup_pending'
            if cancel := self._subscriptions.pop(session_id, None):
                cancel()
            if live is not None:
                live._pending_reads.clear()
                live._set_state('closed')
                with self._guard:
                    del self._sessions[session_id]
            else:
                self.journal.state(session_id, 'closed')
            with self._guard:
                self._unverified.discard(session_id)
            return 'closed'

    def _recover(self) -> None:
        '''核实旧进程、授权意图和绑定前驱。例如在新旧绑定提交边界重启也不会热切换。'''
        from agent_org.harness.sandbox_delivery import DeliveryLedger
        DeliveryLedger.expire_restarted_bindings(self.state_directory)
        for row in self.journal.bindings():
            if not self._confirm_old_jobs(row['id']):
                self._unverified.add(row['id'])
                self.journal.state(row['id'], 'cleanup_pending', reason='原进程组退出待核实')
        excluded = {self.journal.workspace_id(sid) for sid in self._unverified}
        self.security.recover(exclude={root for root in excluded if root is not None})
        for row in self.journal.bindings():
            sid = row['id']
            if sid in self._unverified or row['state'] in ('closed', 'failed'):
                continue
            if row['state'] in ('closing', 'cleanup_pending'):
                self.close_session(sid)
                continue
            if row['previous'] and self.journal.binding(row['previous'])['state'] != 'closed':
                continue
            # 回执丢失时原 id 仍由唯一约束定位。独立工作区的绑定失败不阻止其余恢复。
            try:
                self._check_recovery_scope(Path(json.loads(row['spec'])['workspace']))
                self._establish(row, recovery=True)
            except (OSError, SandboxError) as exc:
                if self.journal.binding(sid)['state'] in ('pausing', 'active'):
                    self.journal.state(sid, 'paused', reason=str(exc))
                continue

    def close(self) -> None:
        '''正常销毁沙箱会话。例如测试或事项结束后用 manager.close() 释放资源。'''
        self._finish(preserve=False)

    def shutdown(self) -> None:
        '''为宿主重启停止运行并保留绑定。示例：先 manager.shutdown()，后续按原 id 取回暂停会话。

        显式 close_session 用于销毁；此入口保留已提交的授权引用，重启后会重新核实。
        '''
        self._finish(preserve=True)

    def _finish(self, *, preserve: bool) -> None:
        '''等待既有绑定请求收尾，并串行回收或保存。例如 shutdown 与 close 竞争同一入口。'''
        from agent_org.harness import configuration as cfg
        with self._shutdown_lock:
            with self._binding_changes:
                if self._closed:
                    return
                self._stopping = True
            try:
                with self._binding_changes:
                    if not self._binding_changes.wait_for(lambda: not self._preparing,
                                                          cfg.SESSION_DRAIN_TIMEOUT_SECONDS):
                        raise SandboxError('CLEANUP_PENDING', '仍有绑定准备未确认退出')
                if preserve:
                    self._preserve_sessions()
                else:
                    for row in self.journal.bindings():
                        if row['state'] not in ('closed', 'failed'):
                            if self.close_session(row['id']) != 'closed':
                                raise SandboxError('CLEANUP_PENDING', '仍有绑定待清理')
                with self._guard:
                    self.journal.close()
                    self._closed = True
            finally:
                with self._guard:
                    self._stopping = False

    def _preserve_sessions(self) -> None:
        '''逐项暂停并保存引用。例如正常退出时让下一宿主按原代次重新核实。'''
        for sid, live in tuple(self._sessions.items()):
            with self.control(live.binding.agent_id):
                row = self.journal.binding(sid)
                if row['state'] not in ('active', 'paused', 'pausing'):
                    if self.close_session(sid) != 'closed':
                        raise SandboxError('CLEANUP_PENDING', '待清理绑定尚未停止')
                    continue
                live._stop_admission('pausing')
                stopped = self.runtime.close_session(sid, live.generation)
                if not live._drain() or not stopped or not self._confirm_old_jobs(sid):
                    raise SandboxError('CLEANUP_PENDING', '仍有在途操作或进程组，尚不能释放宿主')
                live._set_state('paused')
                self._subscriptions.pop(sid)()
                self.security.detach(sid)
                self.files.observations.clear_session(sid)
                with live._cv:
                    live._state = 'detached'
                    live._pending_reads.clear()
                del self._sessions[sid]

    def __enter__(self) -> SandboxManager:
        '''进入宿主的生命周期。例如 with SandboxManager(private_dir) as manager。'''
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        '''退出时核实所有会话清理结果。例如 with 结束后状态目录可重新打开。'''
        self.close()
