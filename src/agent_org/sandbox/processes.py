'''管理具有会话归属的本机作业、并发名额、双流输出、输入、等待与退出确认。'''

from __future__ import annotations

import base64
import codecs
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from io import BufferedReader
import logging
from pathlib import Path
from threading import Condition, Event, Lock, Thread, get_native_id
from time import monotonic, time
from typing import BinaryIO, Protocol
from uuid import UUID, uuid4

from agent_org.harness import configuration as cfg
from .contracts import SandboxError
from .process_output import OutputBuffer


class ProcessError(SandboxError):
    '''报告带稳定错误码的作业请求失败，示例 ProcessError('JOB_NOT_FOUND', '作业已失效')。'''

class ProcessGroup(Protocol):
    '''执行器向监控层提供的组句柄接口；示例为 windows_process.WindowsProcess。'''

    streams: dict[str, BinaryIO]

    def prepare(self, shell: Path, token: object | None, cwd: Path, command: str) -> None: ...
    def resume(self) -> None: ...
    def terminate(self) -> None: ...
    def empty(self) -> bool: ...
    def confirm_termination(self) -> bool: ...
    def wait_group(self) -> int: ...
    def close(self) -> None: ...


_TERMINAL = frozenset({'succeeded', 'failed', 'cancelled', 'timed_out'})
_EVENT_FOR_END = {
    'succeeded': 'JOB_COMPLETED', 'failed': 'JOB_FAILED',
    'timed_out': 'JOB_TIMED_OUT', 'cancelled': 'JOB_CANCELLED',
}
Snapshot = dict[str, object]
EventListener = Callable[[Snapshot], None]
PendingEvent = tuple[Snapshot, tuple[EventListener, ...]]


@dataclass(slots=True)
class _Interaction:
    '''保存后端明确请求与答复状态；示例由 report_interaction 创建。'''

    id: str
    prompt: str
    choices: tuple[str, ...]
    output_range: tuple[int, int] | None
    detected_at: float = field(default_factory=time)
    state: str = 'waiting_input'


@dataclass(slots=True)
class _Job:
    '''登记一次启动的归属、计时和原生资源；示例由 ProcessRuntime.run 分配。'''

    id: str
    session_id: str
    agent_id: str
    generation: int
    call_id: str
    command: str
    cwd: Path
    timeout_ms: int
    quiet_seconds: float | None
    buffer: OutputBuffer
    group: ProcessGroup | None = None
    status: str = 'starting'
    started_at: float | None = None
    started_mono: float | None = None
    finished_at: float | None = None
    finished_mono: float | None = None
    last_output_at: float | None = None
    last_output_mono: float | None = None
    last_input_at: float | None = None
    last_health_check_at: float | None = None
    output_gen: int = 0
    quiet_gen: int | None = None
    sequence: int = 0
    stop_reason: str | None = None
    error: str | None = None
    exit_code: int | None = None
    group_exited: bool = False
    watching_exit: bool = False
    readers: list[Thread] = field(default_factory=list)
    reader_threads: set[int] = field(default_factory=set)
    output_complete: bool = True
    users: int = 0
    interaction: _Interaction | None = None
    input_lock: Lock = field(default_factory=Lock)
    input_thread: int | None = None
    input_queue: deque[object] = field(default_factory=deque)
    cleanup_lock: Lock = field(default_factory=Lock)


def _native_group(job_id: str) -> ProcessGroup:
    '''按需加载 Windows 后端，示例 _native_group(job_id)。'''
    from .windows_process import WindowsProcess
    return WindowsProcess(job_id)


def _duration(name: str, value: int, maximum: int, *, zero: bool = False) -> None:
    '''按本工具上限校验显式毫秒数，示例 _duration('timeout_ms', 500, limit)。'''
    if type(value) is not int or not (0 if zero else 1) <= value <= maximum:
        raise ProcessError('INVALID_ARGUMENT', f'{name} 必须是合法范围内的毫秒整数')


def validate_start(
    command: str, yield_time_ms: int, timeout_ms: int,
    no_change_timeout_seconds: float | None = None,
) -> float | None:
    '''审批前核验原始命令与独立期限，返回本作业的有效静默阈值。

    示例：validate_start("pwd", 0, 5000) 使用配置中的可选静默策略。
    '''
    _duration('yield_time_ms', yield_time_ms, cfg.JOB_MAX_YIELD_MS, zero=True)
    _duration('timeout_ms', timeout_ms, cfg.JOB_MAX_TIMEOUT_MS)
    quiet = no_change_timeout_seconds
    if quiet is None and cfg.JOB_NO_CHANGE_ENABLED:
        quiet = cfg.JOB_DEFAULT_NO_CHANGE_SECONDS
    if quiet is not None and (
        not cfg.JOB_NO_CHANGE_ENABLED or type(quiet) not in (float, int)
        or not 0 < quiet <= cfg.JOB_MAX_NO_CHANGE_SECONDS
    ):
        raise ProcessError('INVALID_ARGUMENT', '无输出阈值须为已获准范围内的正秒数')
    if not isinstance(command, str) or not command.strip() or '\0' in command:
        raise ProcessError('INVALID_ARGUMENT', 'command 需要不含 NUL 字符的非空 PowerShell 脚本')
    return quiet


class ProcessRuntime:
    '''共享宿主内的命令名额并管理单次运行的实际事实。

    示例：runtime = ProcessRuntime()，宿主为 run 传入预留的 job_id 和会话令牌。
    runtime.read_output(session_id, generation, job_id, 0) 可读首个输出页。
    '''

    def __init__(
        self, group_factory: Callable[[str], ProcessGroup] = _native_group, *,
        explicit_interactions: bool = False, host_assembly: Path | None = None,
    ) -> None:
        '''准备内存注册表；示例 ProcessRuntime() 使用本机 Job Object。'''
        self._host_assembly: Path | None = None
        if host_assembly is not None:
            from .windows_process import WindowsProcess
            if group_factory is not _native_group or not host_assembly.is_absolute():
                raise ValueError('结构化 Host 需要宿主指定的本机程序集绝对路径')
            self._host_assembly = host_assembly.resolve(strict=True)
            group_factory = partial(WindowsProcess, host_assembly=self._host_assembly)
        elif explicit_interactions and group_factory is _native_group:
            raise ValueError('普通 PowerShell 管道不能声明支持明确交互')
        self._factory: Callable[[str], ProcessGroup] = group_factory
        self.explicit_interactions: bool = explicit_interactions or host_assembly is not None
        self._changed: Condition = Condition()
        self._jobs: dict[str, _Job] = {}
        self._closed: set[tuple[str, int]] = set()
        self._listeners: dict[tuple[str, int], set[EventListener]] = {}
        self._pending: OrderedDict[tuple[str, object], PendingEvent] = OrderedDict()
        self._dispatching: bool = False

    @property
    def host_assembly(self) -> Path | None:
        '''供宿主持久核对的实际程序集路径。示例：普通管道的 runtime.host_assembly 为 None。'''
        return self._host_assembly

    @staticmethod
    def recover_job(job_id: str) -> bool:
        '''可信重启清理，示例 runtime.recover_job(job_id) 返回整组退出是否已确认。'''
        from .windows_process import recover_job
        return recover_job(job_id)

    def probe(
        self, shell: Path, token: object | None, cwd: Path, *, probe_id: str | None = None,
    ) -> None:
        '''用相同令牌与归组路径实测独立探针。宿主传持久意图可推导的 probe_id，
        例如 runtime.probe(pwsh, token, root, probe_id='probe-' + sid)，重启可据此核实。
        '''
        probe = ProcessRuntime(self._factory, explicit_interactions=self.explicit_interactions)
        identity = uuid4().hex if probe_id is None else probe_id
        # 探针有独立的时间预算，不挤占业务名额，也不受业务前台期限上限影响。
        job = _Job(
            # 73 是固定的探针协议回执，和 Windows/PowerShell 的普通启动成功码不同。
            identity, identity, identity, 1, identity, 'exit 73', cwd,
            cfg.JOB_PROBE_TIMEOUT_MS, None,
            OutputBuffer(cfg.JOB_OUTPUT_MAX_CHARS, cfg.JOB_OUTPUT_PAGE_CHARS),
        )
        probe._jobs[job.id] = job
        try:
            probe._launch(job, shell, token, Event())
            with probe._changed:
                probe._changed.wait_for(
                    lambda: job.status in _TERMINAL or job.status == 'state_unknown',
                    cfg.JOB_PROBE_TIMEOUT_MS / 1000 + cfg.JOB_CLEANUP_TIMEOUT_SECONDS,
                )
            if job.status != 'failed' or job.exit_code != 73 or not job.group_exited:
                message = job.error or job.buffer.page(0)['stderr'] or job.status
                raise ProcessError('EXECUTOR_UNAVAILABLE', f'PowerShell 绑定探针失败，{message}')
        finally:
            if not probe.close_session(identity, 1):
                raise ProcessError('JOB_STATE_UNKNOWN', '绑定探针的进程组退出待确认')

    def _summary(self, job: _Job) -> Snapshot:
        '''拍摄同一锁内的状态快照；示例 self._summary(job)['status']。'''
        current = job.finished_mono if job.finished_mono is not None else monotonic()
        last = job.last_output_mono if job.last_output_mono is not None else job.started_mono
        quiet = (
            job.status == 'running' and not job.group_exited
            and job.quiet_gen is not None and job.quiet_gen == job.output_gen
        )
        interaction = job.interaction
        return {
            'job_id': job.id, 'session_id': job.session_id, 'agent_id': job.agent_id,
            'binding_generation': job.generation, 'call_id': job.call_id,
            'command': job.command, 'cwd': str(job.cwd), 'status': job.status,
            'started_at': job.started_at, 'finished_at': job.finished_at,
            'elapsed_seconds': current - job.started_mono if job.started_mono is not None else 0,
            'timeout_ms': job.timeout_ms,
            'deadline': job.started_at + job.timeout_ms / 1000 if job.started_at else None,
            'process_group_exited': job.group_exited, 'exit_code': job.exit_code,
            'termination_reason': job.stop_reason, 'error': job.error, 'io_mode': 'pipe',
            'last_output_at': job.last_output_at, 'last_input_at': job.last_input_at,
            'last_health_check_at': job.last_health_check_at,
            'seconds_since_last_output': current - last if last is not None else None,
            'no_change_timeout_seconds': job.quiet_seconds,
            'output_generation': job.output_gen,
            'last_no_change_notified_generation': job.quiet_gen,
            'health_status': 'no_output' if quiet else (
                'unknown' if job.status == 'state_unknown' else 'normal'
            ),
            'health_reason': (
                '当前代次达到无输出阈值' if quiet else job.error if job.status == 'state_unknown' else None
            ),
            'output_cursor': job.buffer.end, 'output_complete': job.output_complete,
            'event_sequence': job.sequence, 'last_progress_at': None,
            'interaction_required': bool(interaction and interaction.state == 'waiting_input'),
            'interaction_id': interaction.id if interaction else None,
            'interaction_state': interaction.state if interaction else None,
            'prompt': interaction.prompt if interaction else None,
            'choices': list(interaction.choices) if interaction else [],
            'output_range': (
                list(interaction.output_range) if interaction and interaction.output_range else None
            ),
            'detected_at': interaction.detected_at if interaction else None,
            'source': 'backend' if interaction else None,
        }

    def _emit(self, job: _Job, kind: str) -> None:
        '''锁内登记一次事实变化，唤醒等待者并把通知留给锁外执行的订阅者。'''
        job.sequence += 1
        self._changed.notify_all()
        listeners = self._listeners.get((job.session_id, job.generation))
        if not listeners:
            return
        event = self._summary(job)
        event.update({
            'type': kind, 'sequence': job.sequence, 'occurred_at': time(),
            'event_id': f'{job.id}/{job.sequence}',
        })
        # 高频输出用作唤醒信号；合并尚未投递的信号并保持最新事件的顺序。
        key = (job.id, kind if kind == 'JOB_OUTPUT_AVAILABLE' else job.sequence)
        self._pending[key] = event, tuple(listeners)
        self._pending.move_to_end(key)
        if not self._dispatching:
            self._dispatching = True
            Thread(target=self._dispatch, daemon=True, name='作业事件投递').start()

    def _dispatch(self) -> None:
        '''在作业锁外通知可信订阅方，示例通过 subscribe_events 接入宿主。'''
        while True:
            with self._changed:
                if not self._pending:
                    self._dispatching = False
                    return
                _, (event, callbacks) = self._pending.popitem(last=False)
            for callback in callbacks:
                try:
                    callback(event.copy())
                except Exception:
                    logging.getLogger(__name__).exception('作业事件订阅者处理失败')

    def subscribe_events(
        self, session_id: str, generation: int, callback: EventListener,
    ) -> Callable[[], None]:
        '''订阅一个绑定的内部事件，示例 remove = runtime.subscribe_events(sid, gen, on_event)。'''
        key = session_id, generation
        with self._changed:
            if key in self._closed:
                raise ProcessError('SESSION_CLOSED', '作业会话已关闭')
            self._listeners.setdefault(key, set()).add(callback)

        def remove() -> None:
            '''撤销本次订阅，示例 remove()。'''
            with self._changed:
                listeners = self._listeners.get(key)
                if listeners:
                    listeners.discard(callback)
                    if not listeners:
                        self._listeners.pop(key)

        return remove

    def _lookup(self, session_id: str, generation: int, job_id: str) -> _Job:
        '''按真实会话和代次核验目标，示例 self._lookup(sid, generation, job_id)。'''
        job = self._jobs.get(job_id)
        if job is None or (job.session_id, job.generation) != (session_id, generation):
            raise ProcessError('JOB_NOT_FOUND', '该作业不在当前绑定中，或其结果已回收')
        return job

    def _prune(self) -> None:
        '''在准入和查询时按终态年龄、容量回收；在途操作持有的结果继续保留。'''
        now = monotonic()
        ended = sorted(
            (job for job in self._jobs.values() if job.status in _TERMINAL and not job.users),
            key=lambda job: job.finished_mono,
        )
        for index, job in enumerate(ended):
            if (len(ended) - index <= cfg.JOB_COMPLETED_MAX_ENTRIES
                    and now - job.finished_mono < cfg.JOB_COMPLETED_TTL_SECONDS):
                break
            del self._jobs[job.id]

    def run(
        self, session_id: str, agent_id: str, generation: int, call_id: str, job_id: str,
        shell: Path, token: object | None, cwd: Path, command: str, yield_time_ms: int,
        timeout_ms: int, no_change_timeout_seconds: float | None, interrupt: Event,
    ) -> Snapshot:
        '''准入一次，前台等待输出事件或本次期限；示例见类文档和 probe。

        限额覆盖正在启动、后台运行及退出待确认的作业。挂起创建之后先排空两路管道，
        恢复线程时登记实际启动时间；等待结束只生成回执，原生进程仍归同一个作业。
        '''
        quiet = validate_start(command, yield_time_ms, timeout_ms, no_change_timeout_seconds)
        with self._changed:
            self._prune()
            if interrupt.is_set() or (session_id, generation) in self._closed:
                raise ProcessError('SESSION_INTERRUPTED', '会话已中断，命令未启动')
            if job_id in self._jobs:
                raise ProcessError('JOB_ID_CONFLICT', '启动标识已被占用，请核实已有回执')
            active = [j for j in self._jobs.values() if j.status not in _TERMINAL]
            if (len(active) >= cfg.MAX_RUNNING_JOBS
                    or sum(j.session_id == session_id for j in active) >= cfg.MAX_JOBS_PER_SESSION):
                raise ProcessError('JOB_LIMIT_REACHED', '运行作业名额已满，可以读取、等待或取消已有作业')
            job = _Job(
                job_id, session_id, agent_id, generation, call_id, command, cwd, timeout_ms, quiet,
                OutputBuffer(cfg.JOB_OUTPUT_MAX_CHARS, cfg.JOB_OUTPUT_PAGE_CHARS), users=1,
            )
            self._jobs[job_id] = job
        try:
            self._launch(job, shell, token, interrupt)
            with self._changed:
                origin = job.started_mono if job.started_mono is not None else monotonic()
                reason = self._wait_locked(
                    [job], 'all', origin + yield_time_ms / 1000, interrupt, {}, 'yield_timeout',
                )
                return self._summary(job) | job.buffer.page(0) | {'wake_reason': reason}
        finally:
            with self._changed:
                job.users -= 1
                self._changed.notify_all()

    def _launch(self, job: _Job, shell: Path, token: object | None, interrupt: Event) -> None:
        '''启动并安排独立监控；各阶段失败都回收所属句柄或登记状态未知。'''
        group: ProcessGroup | None = None
        try:
            group = self._factory(job.id)
            group.prepare(shell, token, job.cwd, job.command)
            streams = ['stdout', 'stderr']
            if 'events' in group.streams:
                streams.append('events')
            for name in streams:
                reader = Thread(
                    target=self._consume_pipe, args=(job, name, group.streams[name]),
                    daemon=True, name=f'作业 {name}',
                )
                reader.start()
                job.readers.append(reader)
            with self._changed:
                job.group = group
                if interrupt.is_set() or job.stop_reason:
                    job.stop_reason = 'cancelled'
                    raise ProcessError('SESSION_INTERRUPTED', '已撤销尚未开始执行的命令')
                group.resume()
                job.status = 'running'
                job.started_mono = monotonic()
                job.started_at = time()
                self._emit(job, 'JOB_STARTED')
                watcher = Thread(
                    target=self._watch_exit, args=(job, group), daemon=True, name='作业退出',
                )
                watcher.start()
                job.watching_exit = True
                Thread(target=self._watch_clock, args=(job,), daemon=True, name='作业期限').start()
        except Exception as error:
            with self._changed:
                watched = job.watching_exit
                if watched:
                    job.error = str(error)
                    self._request_stop_locked(job, 'failed')
            if watched:
                self._terminate(job)
                return
            confirmed = group is None
            try:
                if group is not None:
                    confirmed = group.confirm_termination()
            except Exception:
                confirmed = False
            if confirmed and group is not None:
                try:
                    self._close_group(job, group)
                except Exception:
                    confirmed = False
            with self._changed:
                # 名称已存在时，本次未取得旧组的所有权，不能以一个空的新所有者证明组已退出。
                if isinstance(error, FileExistsError):
                    confirmed = False
                    group = None
                job.group = None if confirmed else group
                job.error = str(error)
                if confirmed:
                    self._finish(job, job.stop_reason or 'failed')
                else:
                    job.status = 'state_unknown'
                    self._emit(job, 'JOB_STATE_UNKNOWN')

    def _consume_pipe(self, job: _Job, name: str, stream: BinaryIO) -> None:
        '''在采集线程退出之前注销真实线程号，以免清理命中已经被系统复用的 ID。'''
        thread_id = get_native_id()
        with self._changed:
            job.reader_threads.add(thread_id)
        try:
            if name == 'events':
                self._read_control(job, stream)
            else:
                self._read_stream(job, name, stream)
        finally:
            with self._changed:
                job.reader_threads.discard(thread_id)

    def _read_stream(self, job: _Job, name: str, stream: BinaryIO) -> None:
        '''连续排空单个管道，按实际字节刷新静默区间，再按 UTF-8 增量解码。'''
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        try:
            while data := stream.read(cfg.JOB_OUTPUT_READ_BYTES):
                decoded = decoder.decode(data)
                with self._changed:
                    if job.status in _TERMINAL:
                        return
                    job.last_output_mono = monotonic()
                    job.last_output_at = time()
                    job.output_gen += 1
                    job.buffer.append(name, decoded)
                    self._emit(job, 'JOB_OUTPUT_AVAILABLE')
            with self._changed:
                if job.status not in _TERMINAL:
                    job.buffer.append(name, decoder.decode(b'', final=True))
        except (OSError, ValueError):
            with self._changed:
                job.output_complete = False
                self._changed.notify_all()

    def _read_control(self, job: _Job, stream: BinaryIO) -> None:
        '''读取 PSHost 的专用 UTF-8 控制帧，普通 stdout/stderr 不参与解析。'''
        try:
            with BufferedReader(stream, buffer_size=cfg.JOB_OUTPUT_READ_BYTES) as source:
                while frame := source.readline(cfg.JOB_INTERACTION_MAX_BYTES + 1):
                    if len(frame) > cfg.JOB_INTERACTION_MAX_BYTES or not frame.endswith(b'\n'):
                        raise ValueError('结构化交互帧超过预算或不完整')
                    parts = frame.rstrip(b'\r\n').split(b'\t')
                    command = parts[0]
                    request = UUID(hex=parts[1].decode('ascii')).hex
                    if command == b'request' and len(parts) >= 3:
                        fields = [
                            base64.b64decode(part, validate=True).decode('utf-8')
                            for part in parts[2:]
                        ]
                        self.report_interaction(
                            job.session_id, job.generation, job.id, fields[0], fields[1:],
                            request_id=request,
                        )
                    elif command in (b'accepted', b'retry') and len(parts) == 2:
                        self.resolve_interaction(
                            job.session_id, job.generation, job.id, request,
                            accepted=command == b'accepted',
                        )
                    else:
                        raise ValueError('无法识别结构化交互帧')
        except (ValueError, IndexError, OSError, ProcessError) as error:
            with self._changed:
                if job.group_exited or job.status != 'running':
                    return
                job.error = f'明确交互通道异常，{error}'
                self._request_stop_locked(job, 'failed')
            self._terminate(job)

    def _watch_clock(self, job: _Job) -> None:
        '''使用单调期限等待状态变化，同一输出代次只登记一次静默事件。'''
        with self._changed:
            hard = job.started_mono + job.timeout_ms / 1000
            while not job.stop_reason and not job.group_exited and job.status not in _TERMINAL:
                now = monotonic()
                until = hard
                if (job.status == 'running' and job.quiet_seconds is not None
                        and job.quiet_gen != job.output_gen):
                    origin = job.last_output_mono or job.started_mono
                    until = min(until, origin + job.quiet_seconds)
                if now < until:
                    self._changed.wait(until - now)
                    continue
                # 线程的退出通知可能还在排队。到期点直接查询一次内核事实，避免
                # 对已退出、仍在排空尾部输出的组发出过时的静默或超时通知。
                try:
                    empty = job.group.empty()
                    job.last_health_check_at = time()
                except Exception as error:
                    empty = False
                    job.error = str(error)
                    if job.status != 'state_unknown':
                        job.status = 'state_unknown'
                        self._emit(job, 'JOB_STATE_UNKNOWN')
                if empty and job.watching_exit:
                    return
                if now >= hard:
                    self._request_stop_locked(job, 'timed_out')
                    break
                if job.status == 'running':
                    job.quiet_gen = job.output_gen
                    self._emit(job, 'JOB_NO_OUTPUT')
            else:
                return
        self._terminate(job)

    def _close_group(self, job: _Job, group: ProcessGroup) -> None:
        '''组退出后有限排空尾部并关闭句柄，无法收回的原生 I/O 保持待清理。'''
        end = monotonic() + cfg.JOB_CLEANUP_TIMEOUT_SECONDS
        cancel_io = getattr(group, 'interrupt_pipe', None)
        for reader in job.readers:
            reader.join(max(0, end - monotonic()))
            if reader.is_alive():
                with self._changed:
                    job.output_complete = False
                    if cancel_io and reader.native_id in job.reader_threads:
                        cancel_io(reader.native_id)
        end = monotonic() + cfg.JOB_CLEANUP_TIMEOUT_SECONDS
        for reader in job.readers:
            if reader.is_alive():
                reader.join(max(0, end - monotonic()))
                if reader.is_alive():
                    raise ProcessError('JOB_STATE_UNKNOWN', '输出未收齐，管道线程仍待回收')
        with self._changed:
            if cancel_io and job.input_thread is not None:
                cancel_io(job.input_thread)
        if not job.input_lock.acquire(timeout=cfg.JOB_CLEANUP_TIMEOUT_SECONDS):
            raise ProcessError('JOB_STATE_UNKNOWN', '进程已退出，管道写入尚待核实')
        try:
            group.close()
        finally:
            job.input_lock.release()

    def _watch_exit(self, job: _Job, group: ProcessGroup) -> None:
        '''确认整组退出、管道排空后一次性发布终态。'''
        try:
            code = group.wait_group()
            with self._changed:
                job.group_exited = True
                job.exit_code = code
                job.last_health_check_at = time()
                self._changed.notify_all()
            self._close_group(job, group)
            with self._changed:
                job.group = None
                self._finish(job, job.stop_reason or ('succeeded' if code == 0 else 'failed'))
        except Exception as error:
            with self._changed:
                job.error = str(error)
                job.status = 'state_unknown'
                self._emit(job, 'JOB_STATE_UNKNOWN')
        finally:
            with self._changed:
                job.watching_exit = False
                self._changed.notify_all()

    def _finish(self, job: _Job, state: str) -> None:
        '''在已确认组退出后归还名额并发布一次终态事件。'''
        job.status = state
        job.group_exited = True
        job.finished_at = time()
        job.finished_mono = monotonic()
        job.interaction = None
        self._emit(job, _EVENT_FOR_END[state])

    def _request_stop_locked(self, job: _Job, reason: str) -> None:
        '''先记录停止原因，主进程退出或请求终止均不能单独归还名额。'''
        job.stop_reason = reason
        job.status = 'stopping'
        if reason == 'timed_out':
            self._emit(job, 'JOB_TIMEOUT_REQUESTED')
        else:
            self._changed.notify_all()

    def _terminate(self, job: _Job) -> None:
        '''锁外终止原组并有限等待。清理超时保留其名额及句柄以待查证。'''
        with self._changed:
            group = job.group
        try:
            if group is not None:
                group.terminate()
                self._recover_unwatched(job)
            with self._changed:
                confirmed = self._changed.wait_for(
                    lambda: job.group_exited or job.status in _TERMINAL,
                    cfg.JOB_CLEANUP_TIMEOUT_SECONDS,
                )
                if not confirmed and job.status == 'stopping':
                    job.status = 'state_unknown'
                    job.error = '已请求终止，整组退出待确认'
                    self._emit(job, 'JOB_STATE_UNKNOWN')
        except Exception as error:
            with self._changed:
                if not job.group_exited:
                    job.status = 'state_unknown'
                    job.error = str(error)
                    self._emit(job, 'JOB_STATE_UNKNOWN')

    def _recover_unwatched(self, job: _Job) -> None:
        '''重新核实中途启动或退出观察失败后留下的组，核实成功才释放资源及名额。'''
        with job.cleanup_lock:
            with self._changed:
                if job.watching_exit or job.status in _TERMINAL or job.group is None:
                    return
                group = job.group
            try:
                if not group.confirm_termination():
                    return
                self._close_group(job, group)
            except Exception as error:
                with self._changed:
                    job.error = str(error)
                return
            with self._changed:
                job.group = None
                self._finish(job, job.stop_reason or 'failed')

    def get_status(self, session_id: str, generation: int, job_id: str) -> Snapshot:
        '''查询绑定内权威状态，示例 runtime.get_status(sid, gen, job_id)。'''
        with self._changed:
            self._prune()
            return self._summary(self._lookup(session_id, generation, job_id))

    def read_output(
        self, session_id: str, generation: int, job_id: str, cursor: int = 0,
    ) -> Snapshot:
        '''读取一页双流输出。示例 runtime.read_output(sid, gen, job_id, cursor)。'''
        with self._changed:
            self._prune()
            job = self._lookup(session_id, generation, job_id)
            try:
                return self._summary(job) | job.buffer.page(cursor)
            except ValueError as error:
                raise ProcessError('INVALID_OUTPUT_CURSOR', '游标超出当前作业的输出范围') from error

    def list_jobs(self, session_id: str, generation: int) -> list[Snapshot]:
        '''列出同一绑定的作业，示例 runtime.list_jobs(sid, gen)。'''
        with self._changed:
            self._prune()
            return [
                self._summary(job) for job in self._jobs.values()
                if (job.session_id, job.generation) == (session_id, generation)
            ]

    def _wait_locked(
        self, jobs: list[_Job], mode: str, end: float, interrupt: Event,
        delivered: Mapping[str, int], timeout_reason: str,
    ) -> str:
        '''在登记与状态检查共享的条件锁内等待，返回一个可解释的解除原因。'''
        while True:
            if interrupt.is_set():
                return 'interrupted'
            if any(job.status == 'failed' and job.started_at is None for job in jobs):
                return 'start_failed'
            states = [job.status in _TERMINAL for job in jobs]
            if (all(states) if mode == 'all' else any(states)):
                return 'completed'
            if any(job.status == 'state_unknown' for job in jobs):
                return 'state_unknown'
            if any(job.status == 'failed' for job in jobs):
                return 'job_failed'
            if any(job.status in {'timed_out', 'cancelled'} for job in jobs):
                return 'job_terminated'
            if any(job.status == 'stopping' for job in jobs):
                timed_out = any(j.stop_reason == 'timed_out' for j in jobs)
                return 'timeout_requested' if timed_out else 'stopping'
            for job in jobs:
                if job.status != 'running' or job.group_exited:
                    continue
                if job.interaction and job.interaction.state == 'waiting_input':
                    return 'interaction_required'
                if job.quiet_gen == job.output_gen and delivered.get(job.id) != job.quiet_gen:
                    return 'no_change_timeout'
            remaining = end - monotonic()
            if remaining <= 0:
                return timeout_reason
            self._changed.wait(remaining)

    def wait(
        self, session_id: str, generation: int, job_ids: Sequence[str], wait_mode: str,
        wait_timeout_ms: int, interrupt: Event,
        delivered_no_output: Mapping[str, int] | None = None,
        cursors: Mapping[str, int] | None = None,
    ) -> Snapshot:
        '''有限等待一组作业，示例 runtime.wait(sid, gen, [job_id], 'any', 500, event)。

        由 Harness 提供已送达的静默代次及输出位置；查询或返回本身不冒充模型送达。
        '''
        _duration('wait_timeout_ms', wait_timeout_ms, cfg.JOB_MAX_WAIT_MS)
        if wait_mode not in {'all', 'any'} or not job_ids or len(set(job_ids)) != len(job_ids):
            raise ProcessError('INVALID_ARGUMENT', '等待要求非空且不重复的作业编号及 all/any 模式')
        with self._changed:
            self._prune()
            targets = [self._lookup(session_id, generation, job_id) for job_id in job_ids]
            for job in targets:
                job.users += 1
            try:
                reason = self._wait_locked(
                    targets, wait_mode, monotonic() + wait_timeout_ms / 1000,
                    interrupt, delivered_no_output or {}, 'wait_timeout',
                )
                return {
                    'wake_reason': reason,
                    'jobs': [
                        self._summary(j) | j.buffer.page((cursors or {}).get(j.id, 0))
                        for j in targets
                    ],
                }
            finally:
                for job in targets:
                    job.users -= 1
                self._changed.notify_all()

    def wake(self) -> None:
        '''宿主设置独立的 interrupt 后唤醒订阅者，示例 interrupt.set() 后 runtime.wake()。'''
        with self._changed:
            self._changed.notify_all()

    def report_interaction(
        self, session_id: str, generation: int, job_id: str, prompt: str,
        choices: Sequence[str] = (), output_range: tuple[int, int] | None = None,
        *, request_id: str | None = None,
    ) -> str:
        '''由可信结构化后端登记实际提示，例如 runtime.report_interaction(sid, gen, job, prompt)。'''
        with self._changed:
            job = self._lookup(session_id, generation, job_id)
            if not self.explicit_interactions or job.status != 'running' or job.group_exited:
                raise ProcessError('INTERACTION_UNAVAILABLE', '当前后端或作业无法报告明确交互')
            if job.interaction is not None:
                raise ProcessError('INTERACTION_PENDING', '该作业的上一请求仍待后端结算')
            request = _Interaction(request_id or uuid4().hex, prompt, tuple(choices), output_range)
            job.interaction = request
            self._emit(job, 'INTERACTION_REQUIRED')
            return request.id

    def resolve_interaction(
        self, session_id: str, generation: int, job_id: str, interaction_id: str, *, accepted: bool,
    ) -> None:
        '''后端确认接受或要求重答，示例 runtime.resolve_interaction(..., accepted=True)。'''
        with self._changed:
            job = self._lookup(session_id, generation, job_id)
            request = job.interaction
            if request is None or request.id != interaction_id:
                raise ProcessError('STALE_INTERACTION', '交互请求已经失效')
            request.state = 'resolved' if accepted else 'waiting_input'
            self._emit(job, 'INTERACTION_RESOLVED' if accepted else 'INTERACTION_REQUIRED')
            if accepted:
                job.interaction = None

    def write_stdin(
        self, session_id: str, generation: int, job_id: str, input: str,
        interaction_id: str | None = None,
    ) -> Snapshot:
        '''顺序提交原始输入字节；示例 runtime.write_stdin(sid, gen, job, 'yes\n', request)。

        在轮到本次输入时复核交互。部分写入或回执丢失时返回状态未知，调用方不能重发。
        '''
        if not isinstance(input, str):
            raise ProcessError('INVALID_ARGUMENT', '输入须为文本')
        with self._changed:
            job = self._lookup(session_id, generation, job_id)
            ticket = object()
            job.input_queue.append(ticket)
            job.users += 1
        try:
            # Condition 的系统线程唤醒次序没有 FIFO 保证。队首才可提交，轮到时重新核实交互。
            with self._changed:
                self._changed.wait_for(lambda: (
                    job.input_queue[0] is ticket or (session_id, generation) in self._closed
                    or job.status != 'running' or job.group_exited
                ))
                if job.input_queue[0] is not ticket:
                    raise ProcessError('INPUT_UNAVAILABLE', '输入等待期间作业或绑定已关闭')
            with job.input_lock:
                with self._changed:
                    if ((session_id, generation) in self._closed
                            or job.status != 'running' or job.group_exited):
                        raise ProcessError('INPUT_UNAVAILABLE', '该作业当前不能接收输入')
                    request = job.interaction
                    if interaction_id is not None and (
                        not request or request.id != interaction_id
                        or request.state != 'waiting_input'
                    ):
                        raise ProcessError('STALE_INTERACTION', '交互编号已失效或输入已提交')
                    if request and request.state != 'waiting_input':
                        raise ProcessError('INPUT_PENDING', '上一份答复的结果仍待确认')
                    data = input.encode('utf-8')
                    if request and 'answers' in job.group.streams:
                        data = request.id.encode('ascii') + b'\t' + base64.b64encode(data) + b'\n'
                        if len(data) > cfg.JOB_INTERACTION_MAX_BYTES:
                            raise ProcessError('INVALID_ARGUMENT', '答复超过结构化交互帧预算')
                        channel = job.group.streams['answers']
                    else:
                        channel = job.group.streams['stdin']
                    if request:
                        request.state = 'submitting'
                    job.input_thread = get_native_id()
                try:
                    remaining = memoryview(data)
                    while remaining:
                        size = channel.write(remaining)
                        if not size:
                            raise OSError('管道未确认写入字节数')
                        remaining = remaining[size:]
                    channel.flush()
                except (OSError, ValueError) as error:
                    with self._changed:
                        if request and request is job.interaction and request.state == 'submitting':
                            request.state = 'input_unknown'
                    raise ProcessError('INPUT_STATE_UNKNOWN', '输入提交结果待确认，不应重发') from error
                finally:
                    with self._changed:
                        job.input_thread = None
                with self._changed:
                    job.last_input_at = time()
                    if request and request is job.interaction and request.state == 'submitting':
                        request.state = 'input_sent'
                    self._emit(job, 'INPUT_SENT')
                    return self._summary(job) | {'input_status': 'submitted'}
        finally:
            with self._changed:
                job.input_queue.remove(ticket)
                job.users -= 1
                self._changed.notify_all()

    def cancel(self, session_id: str, generation: int, job_id: str) -> Snapshot:
        '''终止指定组；示例 runtime.cancel(sid, gen, job_id)，返回当前实际状态。'''
        with self._changed:
            job = self._lookup(session_id, generation, job_id)
            uncertain = job.status == 'state_unknown'
            stop = job.status not in _TERMINAL and not job.group_exited and not job.stop_reason
            if stop:
                self._request_stop_locked(job, 'cancelled')
        if stop or uncertain:
            self._terminate(job)
        return self.get_status(session_id, generation, job_id)

    def close_session(self, session_id: str, generation: int) -> bool:
        '''关闭准入并回收本绑定全部作业，示例 runtime.close_session(sid, gen)。'''
        key = session_id, generation
        with self._changed:
            self._closed.add(key)
            jobs = [j for j in self._jobs.values() if (j.session_id, j.generation) == key]
            uncertain = [j for j in jobs if j.status == 'state_unknown']
            stops = [
                j for j in jobs
                if j.status not in _TERMINAL and not j.stop_reason and not j.group_exited
            ]
            for job in stops:
                self._request_stop_locked(job, 'cancelled')
        for job in stops + [job for job in uncertain if job not in stops]:
            self._terminate(job)
        with self._changed:
            confirmed = self._changed.wait_for(
                lambda: all(j.status in _TERMINAL and not j.users for j in jobs),
                cfg.JOB_CLEANUP_TIMEOUT_SECONDS,
            )
            if confirmed:
                self._listeners.pop(key, None)
            return confirmed
