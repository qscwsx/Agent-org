'''管理受管文件的条件提交、单目标排队、调用回执和会话观测。'''
from __future__ import annotations

import hashlib
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING

from agent_org.harness import configuration
from .contracts import SandboxError
from .storage import connect

if TYPE_CHECKING:
    from .windows_security import SecurityContext


class SandboxFileError(SandboxError):
    '''文件或授权边界的结构化错误。示例：SandboxFileError("STALE_VERSION", "请重读文件")。'''

@dataclass(frozen=True)
class FileRead:
    '''同一打开对象的内容与版本。示例：result.complete 为真时可以登记整文件观测。'''

    target_key: str
    data: bytes | None
    version: str | None
    complete: bool
    total_bytes: int
    offset: int


@dataclass(frozen=True)
class FileChange:
    '''已确认的修改回执。示例：change.version 可作为该会话的下一次写入条件。'''

    target_key: str
    version: str


@dataclass
class _LockEntry:
    '''一个活动目标的互斥锁和引用数，登记后才允许排队。'''

    mutex: Lock = field(default_factory=Lock)
    refs: int = 0


class FileLockRegistry:
    '''所有会话共享的单目标互斥锁表。示例：with registry.hold(key, cancel): ...。'''

    def __init__(self) -> None:
        '''创建空表，例如 FileLockRegistry()。'''
        self._guard: Lock = Lock()
        self._entries: dict[str, _LockEntry] = {}

    def __len__(self) -> int:
        '''返回仍有等待者或持有者的目标数。'''
        with self._guard:
            return len(self._entries)

    @contextmanager
    def hold(
        self, key: str, cancel: Event | None = None, timeout: float | None = None,
    ) -> Iterator[None]:
        '''按键占用文件锁。timeout 以秒计，取消或超时只释放本请求的引用。'''
        with self._guard:
            entry = self._entries.setdefault(key, _LockEntry())
            entry.refs += 1
        acquired = False
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while cancel is None or not cancel.is_set():
                if cancel is None and deadline is None:
                    acquired = entry.mutex.acquire()
                else:
                    period = configuration.FILE_LOCK_CANCEL_CHECK_SECONDS
                    if deadline is not None:
                        period = max(0, min(period, deadline - time.monotonic()))
                    acquired = entry.mutex.acquire(timeout=period)
                if acquired:
                    if cancel is not None and cancel.is_set():
                        break
                    yield
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    raise SandboxFileError('FILE_LOCK_TIMEOUT', '等待该文件的修改已到期。')
            raise SandboxFileError('CANCELLED', '等待文件锁时已取消。')
        finally:
            if acquired:
                entry.mutex.release()
            with self._guard:
                entry.refs -= 1
                if not entry.refs:
                    del self._entries[key]


class FileObservationStore:
    '''每个会话独立保留最近的完整版本。示例：store.record(session, key, version)。'''

    def __init__(self, capacity: int) -> None:
        '''capacity 为单会话最大条数，示例：FileObservationStore(8)。'''
        if capacity < 1:
            raise ValueError('文件观测容量须为正数。')
        self._capacity: int = capacity
        self._guard: Lock = Lock()
        self._sessions: dict[str, OrderedDict[str, str | None]] = {}

    def get(self, session_id: str, key: str) -> str | None:
        '''返回匹配条件。已确认不存在与未观测在写入时均对应仅新建。'''
        with self._guard:
            entries = self._sessions.get(session_id)
            if entries is None or key not in entries:
                return None
            entries.move_to_end(key)
            return entries[key]

    def observed(self, session_id: str, key: str) -> bool:
        '''查询是否有观测。例如 observed 为真且 get 为空表示已确认不存在。'''
        with self._guard:
            return key in self._sessions.get(session_id, {})

    def snapshot(self, session_id: str) -> dict[str, str | None]:
        """复制本代有限的已确认版本，供批次内动态确定写入目标的工具使用。"""
        with self._guard:
            return dict(self._sessions.get(session_id, {}))

    def record(self, session_id: str, key: str, version: str | None) -> None:
        '''登记已送达的完整读取或本请求已确认的提交，version=None 表示不存在。'''
        with self._guard:
            entries = self._sessions.setdefault(session_id, OrderedDict())
            entries[key] = version
            entries.move_to_end(key)
            if len(entries) > self._capacity:
                entries.popitem(last=False)

    def invalidate(self, session_id: str, key: str) -> None:
        '''提交结果未知时移除该目标的旧观测。'''
        with self._guard:
            if entries := self._sessions.get(session_id):
                entries.pop(key, None)

    def clear_session(self, session_id: str) -> None:
        '''在会话销毁或重绑时释放其全部观测。'''
        with self._guard:
            self._sessions.pop(session_id, None)


class FileBackend:
    '''同一宿主持有一个实例。示例：backend.write(ctx, "纪要.txt", data, None, call_id)。'''

    def __init__(
        self, state_directory: Path, observations: FileObservationStore | None = None,
    ) -> None:
        '''在宿主私有目录登记提交意图。正常文件观测只驻留内存。'''
        self.observations: FileObservationStore = observations or FileObservationStore(
            configuration.FILE_OBSERVATION_MAX_ENTRIES_PER_SESSION
        )
        self.locks: FileLockRegistry = FileLockRegistry()
        state_directory.mkdir(parents=True, exist_ok=True)
        self._state: Path = state_directory
        with closing(connect(self._state)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS file_commits(
                session TEXT, call TEXT, target TEXT NOT NULL, request BLOB NOT NULL,
                expected TEXT, phase TEXT NOT NULL, result TEXT,
                PRIMARY KEY(session,call))''')

    @staticmethod
    def target_key(context: SecurityContext, path: str | Path) -> str:
        '''取得路径的规范化目标键。示例：用于整批写入固定观测条件。'''
        from .windows_files import target_key
        return target_key(context, path)

    @staticmethod
    def display_path(target_key: str) -> str:
        '''从不透明目标标识取出审批显示路径。例如审批仅显示磁盘位置。'''
        return target_key.partition('|')[0]

    @staticmethod
    def probe_write(context: SecurityContext) -> None:
        '''仅以事务句柄打开工作区，绑定前核实安全发布能力，全程不写入业务文件。'''
        from .windows_files import probe_write
        probe_write(context)

    def read(
        self, context: SecurityContext, path: str | Path, max_bytes: int | None = None,
        *, offset: int = 0,
    ) -> FileRead:
        '''读取一个字节区间。示例：read(ctx, path, 256, offset=256) 读取下一页。'''
        from .windows_files import read_file
        return read_file(context, path, max_bytes, offset)

    def write(
        self, context: SecurityContext, path: str | Path, data: bytes,
        condition: str | None, call_id: str, cancel: Event | None = None, *,
        expected_target_key: str | None = None,
    ) -> FileChange:
        '''在目标锁内登记意图、检查旧版本、原子发布并记账。相同调用不会再次写盘。'''
        from .windows_files import publish
        from .win_handles import local_path
        if context.profile == 'read-only':
            raise SandboxFileError('PERMISSION_DENIED', '只读会话禁止修改文件。')
        requested = local_path(context.workspace, path)
        if context.profile == 'workspace-write' and (
            not requested.is_relative_to(context.workspace) or requested == context.workspace
        ):
            raise SandboxFileError('TARGET_OUTSIDE_WORKSPACE', '目标超出该会话可写工作区。')
        if not call_id or not isinstance(data, bytes):
            raise ValueError('写入需要宿主调用标识及 bytes 数据。')
        key = self.target_key(context, path)
        if expected_target_key is not None and key != expected_target_key:
            raise SandboxFileError('TARGET_CHANGED', '目标与审批时解析的对象不同。')
        # 摘要只用于验证相同调用号的请求内容一致，磁盘版本来自对象元数据。
        request = hashlib.blake2b(data).digest()
        identity = (context.session_id, call_id)
        with self.locks.hold(key, cancel), closing(connect(self._state)) as db:
            with db:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO file_commits VALUES(?,?,?,?,?,'prepared',NULL)",
                    (*identity, key, request, condition),
                ).rowcount
                if not inserted:
                    target, digest, phase, result = db.execute(
                        'SELECT target,request,phase,result FROM file_commits WHERE session=? AND call=?',
                        identity,
                    ).fetchone()
                    if (target, digest) != (key, request):
                        raise SandboxFileError('CALL_CONFLICT', '同一调用标识已用于不同请求。')
                    if phase == 'done':
                        return FileChange(key, result)
                    if phase == 'failed':
                        raise SandboxFileError(result, '该请求已被拒绝。请按原因重新发起调用。')
                    self.observations.invalidate(context.session_id, key)
                    raise SandboxFileError('WRITE_STATE_UNKNOWN', '此前提交尚未核实，请重新读取。')

            try:
                change = publish(context, path, key, data, condition)
            except SandboxFileError as exc:
                if exc.code == 'WRITE_STATE_UNKNOWN':
                    self.observations.invalidate(context.session_id, key)
                else:
                    with db:
                        db.execute("UPDATE file_commits SET phase='failed',result=? "
                                   "WHERE session=? AND call=?", (exc.code, *identity))
                raise
            try:
                with db:
                    db.execute("UPDATE file_commits SET phase='done',result=? WHERE session=? AND call=?",
                               (change.version, *identity))
            except sqlite3.Error as exc:
                self.observations.invalidate(context.session_id, key)
                raise SandboxFileError('WRITE_STATE_UNKNOWN', '文件已发布，回执尚未保存。') from exc
            self.observations.record(context.session_id, key, change.version)
            return change

    def clear_session(self, session_id: str) -> None:
        '''关闭已停止准入的会话后回收回执和观测，保留未知提交供宿主核实。'''
        self.observations.clear_session(session_id)
        with closing(connect(self._state)) as db, db:
            settled = "DELETE FROM file_commits WHERE session=? AND phase IN ('done','failed')"
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='calls'").fetchone():
                # 不能销毁文件事务已确认、宿主却来不及落回执的唯一归因证据。
                settled += ''' AND NOT EXISTS (SELECT 1 FROM calls
                    WHERE calls.session=file_commits.session AND calls.id=file_commits.call
                    AND calls.receipt IS NULL)'''
            db.execute(settled, (session_id,))

    def receipt(self, session_id: str, call_id: str) -> dict[str, object] | None:
        '''按本次提交账本对账。例如可在重启后补齐已落盘的文件工具回执。'''
        with closing(connect(self._state)) as db:
            row = db.execute('SELECT phase,result FROM file_commits WHERE session=? AND call=?',
                             (session_id, call_id)).fetchone()
        if row is None:
            return None
        if row['phase'] == 'done':
            return {'success': True, 'status': 'written'}
        if row['phase'] == 'failed':
            return SandboxFileError(row['result'], '原文件提交已被拒绝。').result()
        return SandboxFileError('WRITE_STATE_UNKNOWN', '原提交尚未核实，请重新读取。').result()
