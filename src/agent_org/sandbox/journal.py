'''在宿主私有 SQLite 库中登记绑定、审批消费、作业名额以及一次性调用的回执。'''
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
from threading import RLock
from typing import BinaryIO
from uuid import uuid4

from agent_org.harness import configuration as config
from .contracts import SandboxError, SessionBinding
from .storage import connect


def document(value: object) -> str:
    '''序列化数据库字段。例如 document({'state': 'paused'}) 可以用 json.loads 还原。'''
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False)


class SandboxJournal:
    '''一个宿主拥有一个状态目录。例如 SandboxJournal(private_dir).bindings() 列出绑定。

    跨进程 Worker 通过同一个宿主访问它。独占锁随进程退出释放，避免第二个宿主把
    仍在运行的第一个宿主误判为崩溃并回收其进程组。
    '''

    def __init__(self, directory: Path) -> None:
        '''创建或打开持久库。例如 journal = SandboxJournal(Path('D:/host/state'))。'''
        directory.mkdir(parents=True, exist_ok=True)
        self.owner: BinaryIO = (directory / 'sandbox.owner').open('a+b')
        try:
            self.owner.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.owner.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.owner.close()
            raise SandboxError('STATE_DIRECTORY_BUSY', '已有宿主管理此状态目录') from exc
        self.lock: RLock = RLock()
        try:
            self.db: sqlite3.Connection = connect(directory)
        except BaseException:
            self.owner.close()
            raise
        try:
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1):
                raise SandboxError('STORAGE_VERSION_UNSUPPORTED', '此状态库需要匹配版本的宿主')
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS bindings (
                    id TEXT PRIMARY KEY, agent TEXT NOT NULL, generation INTEGER NOT NULL,
                    spec TEXT NOT NULL, state TEXT NOT NULL, user_paused INTEGER NOT NULL,
                    request TEXT NOT NULL UNIQUE, previous TEXT REFERENCES bindings(id),
                    reason TEXT, UNIQUE(agent,generation)
                );
                CREATE TABLE IF NOT EXISTS calls (
                    session TEXT NOT NULL REFERENCES bindings(id), id TEXT NOT NULL,
                    name TEXT NOT NULL, fingerprint BLOB NOT NULL, target TEXT,
                    phase TEXT NOT NULL, decision TEXT, job TEXT, receipt TEXT,
                    PRIMARY KEY(session,id)
                );
                CREATE TABLE IF NOT EXISTS reservations (
                    job TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES bindings(id)
                );
                CREATE TABLE IF NOT EXISTS executors (
                    session TEXT PRIMARY KEY REFERENCES bindings(id), path TEXT, assembly TEXT,
                    interactions INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_facts (
                    job TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES bindings(id),
                    terminal TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS private_key (id INTEGER PRIMARY KEY, value BLOB NOT NULL);
                PRAGMA user_version=1;
            """)
            with self.db:
                self.db.execute('INSERT OR IGNORE INTO private_key VALUES(1,?)',
                                (secrets.token_bytes(32),))
            self._key: bytes = self.db.execute('SELECT value FROM private_key').fetchone()[0]
        except BaseException:
            self.close()
            raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        '''串行短事务。例如 with journal.transaction() as db 可同时确认状态及回执。'''
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            yield self.db

    def bindings(self) -> list[sqlite3.Row]:
        '''按代次枚举控制记录。例如恢复时先检查旧会话的作业。'''
        with self.lock:
            return self.db.execute('SELECT * FROM bindings ORDER BY agent,generation').fetchall()

    def binding(self, session_id: str) -> sqlite3.Row:
        '''查指定代次。例如 journal.binding(sid)['state'] 返回已提交的状态。'''
        with self.lock:
            row = self.db.execute('SELECT * FROM bindings WHERE id=?', (session_id,)).fetchone()
        if row is None:
            raise SandboxError('SESSION_NOT_FOUND', '未找到此沙箱会话')
        return row

    def workspace_id(self, session_id: str) -> str | None:
        '''返回授予该绑定的物理工作区标识。例如重启时用它隔离未收回的原进程组。'''
        with self.lock:
            row = self.db.execute('SELECT root FROM workspace_refs WHERE session=?',
                                  (session_id,)).fetchone()
        return row[0] if row else None

    def plan(self, spec: SessionBinding, request: str, previous: str | None) -> sqlite3.Row:
        '''先保存唯一新代次及其前驱。例如 plan(new, change_id, old_id) 登记暂停重绑意图。'''
        if not isinstance(request, str) or not request.strip():
            raise SandboxError('INVALID_ARGUMENT', '绑定变更需要非空的宿主请求标识')
        encoded = document(spec.document())
        with self.transaction() as db:
            existing = db.execute('SELECT * FROM bindings WHERE request=?', (request,)).fetchone()
            if existing is not None:
                if existing['spec'] != encoded or existing['previous'] != previous:
                    raise SandboxError('REQUEST_CONFLICT', '该标识已用于另一项绑定选择')
                return existing
            latest = db.execute(
                'SELECT * FROM bindings WHERE agent=? ORDER BY generation DESC LIMIT 1',
                (spec.agent_id,),
            ).fetchone()
            if previous is None:
                if (latest and latest['state'] == 'failed' and latest['previous']
                        and latest['user_paused']):
                    raise SandboxError('PAUSE_REQUIRED', '上次重绑未成功，请重新选择并显式恢复')
                if latest and latest['state'] not in ('closed', 'failed'):
                    raise SandboxError('AGENT_ALREADY_BOUND', '已有绑定，请在用户暂停后重绑')
            else:
                old = self.binding(previous)
                if (old['agent'] != spec.agent_id or not old['user_paused']
                        or old['state'] not in ('paused', 'closed')):
                    raise SandboxError('PAUSE_REQUIRED', '请先由用户主动暂停并确认所有在途调用已退出')
                if latest['id'] != previous and not (
                    latest['previous'] == previous and latest['state'] == 'failed'
                ):
                    raise SandboxError('STALE_BINDING', '另一个权限选择已取代本次请求')
            sid = uuid4().hex
            generation = 1 if latest is None else latest['generation'] + 1
            db.execute(
                'INSERT INTO bindings VALUES(?,?,?,?,?,?,?,?,NULL)',
                (sid, spec.agent_id, generation, encoded, 'preparing', int(previous is not None),
                 request, previous),
            )
            if previous:
                db.execute("UPDATE bindings SET state='closing' WHERE id=? AND state='paused'",
                           (previous,))
            return self.binding(sid)

    def state(self, sid: str, state: str, *, user_paused: bool | None = None,
              reason: str | None = None) -> None:
        '''提交一个控制阶段。例如 state(sid,'paused',user_paused=True)。'''
        with self.transaction() as db:
            db.execute('UPDATE bindings SET state=?, user_paused=coalesce(?,user_paused), '
                       'reason=? WHERE id=?', (state, user_paused, reason, sid))

    def pin_executor(self, sid: str, shell: Path | None, assembly: Path | None,
                     interactions: bool) -> None:
        '''固定已验证的执行环境。例如重启后拒绝从另一个安装目录运行相同代次的脚本。'''
        paths = (os.path.normcase(str(shell)) if shell else None,
                 os.path.normcase(str(assembly)) if assembly else None, int(interactions))
        with self.transaction() as db:
            db.execute('INSERT OR IGNORE INTO executors VALUES(?,?,?,?)', (sid, *paths))
            saved = db.execute('SELECT path,assembly,interactions FROM executors WHERE session=?',
                               (sid,)).fetchone()
            if tuple(saved) != paths:
                raise SandboxError('EXECUTOR_CHANGED', '该代绑定的执行环境发生变化，需要可信重绑')

    @staticmethod
    def _require_grant(db: sqlite3.Connection, sid: str) -> None:
        '''同一准入事务内核对共享授权。例如隔离中的工作区不能消费旧审批。'''
        row = db.execute(
            'SELECT g.phase FROM workspace_refs r LEFT JOIN workspace_grants g ON g.root=r.root '
            'WHERE r.session=?', (sid,),
        ).fetchone()
        if row is None or row['phase'] not in (None, 'active'):
            raise SandboxError('CLEANUP_PENDING', '该会话的工作区授权尚待核实')

    def prepare_call(self, sid: str, call_id: str, name: str, arguments: Mapping[str, object],
                     target: str | None) -> bool:
        '''登记不可变调用。返回 False 表示已有同一调用，禁止再次提交副作用。

        示例：两次 prepare_call(sid, cid, 'write_stdin', args, jid) 只有首次返回 True。
        用带密钥的认证码区分不同正文，数据库无需保存或暴露可离线枚举的输入明文。
        '''
        signed = document([name, arguments, target]).encode()
        tag = hmac.digest(self._key, signed, 'sha256')
        with self.transaction() as db:
            row = db.execute('SELECT fingerprint FROM calls WHERE session=? AND id=?',
                             (sid, call_id)).fetchone()
            if row is not None:
                if not hmac.compare_digest(row[0], tag):
                    raise SandboxError('REQUEST_CONFLICT', '同一调用标识的操作或参数发生变化')
                return False
            db.execute("INSERT INTO calls(session,id,name,fingerprint,target,phase) "
                       "VALUES(?,?,?,?,?,'prepared')", (sid, call_id, name, tag, target))
            return True

    def admit(self, sid: str, cid: str, decision: str, job_id: str | None) -> None:
        '''准入点一次消费审批并预留作业。例如 admit(sid,cid,'approve_once',jid)。'''
        with self.transaction() as db:
            if self.binding(sid)['state'] != 'active':
                raise SandboxError('SESSION_INACTIVE', '当前绑定已停止派发')
            self._require_grant(db, sid)
            if job_id:
                global_count, local_count = db.execute(
                    'SELECT count(*),count(CASE WHEN session=? THEN 1 END) FROM reservations',
                    (sid,),
                ).fetchone()
                if global_count >= config.MAX_RUNNING_JOBS or local_count >= config.MAX_JOBS_PER_SESSION:
                    raise SandboxError('JOB_LIMIT_REACHED', '作业名额已满，可以查询或取消已有作业')
                db.execute('INSERT INTO reservations VALUES(?,?)', (job_id, sid))
            saved = db.execute("UPDATE calls SET phase='admitted',decision=?,job=? "
                               "WHERE session=? AND id=? AND phase='prepared'",
                               (decision, job_id, sid, cid))
            if saved.rowcount != 1:
                raise SandboxError('INVALID_CALL_STATE', '该调用已准入或已结算')

    def finish(self, sid: str, cid: str, result: Mapping[str, object]) -> None:
        '''持久化实际回执。例如文件发布后才调用 finish(sid,cid,result)。'''
        with self.transaction() as db:
            db.execute("UPDATE calls SET phase='settled', receipt=? WHERE session=? AND id=?",
                       (document(result), sid, cid))

    def receipt(self, sid: str, cid: str) -> dict[str, object] | None:
        '''恢复原调用的真实阶段。例如准入后丢失启动回执时返回 state_unknown 及原作业标识。'''
        with self.lock:
            row = self.db.execute('SELECT * FROM calls WHERE session=? AND id=?',
                                  (sid, cid)).fetchone()
        if row is None:
            return None
        if row['receipt'] is not None:
            return json.loads(row['receipt'])
        admitted = row['phase'] == 'admitted'
        result = SandboxError(
            'EXECUTION_STATE_UNKNOWN' if admitted else 'CALL_NOT_ADMITTED',
            '已登记执行意图，需核实原调用' if admitted else '此调用尚未获准执行',
        ).result()
        result['status'] = 'state_unknown' if admitted else 'not_started'
        if row['job']:
            result['job_id'] = row['job']
        return result

    def jobs(self, sid: str) -> tuple[str, ...]:
        '''列出尚需核实的原进程组。例如宿主重启后按这些命名对象核实退出。'''
        with self.lock:
            return tuple(row[0] for row in self.db.execute(
                'SELECT job FROM reservations WHERE session=?', (sid,)))

    def release_job(self, sid: str, job_id: str) -> None:
        '''核实整组退出后归还一次。例如重复 release_job(sid,jid) 无额外效果。'''
        with self.transaction() as db:
            db.execute('DELETE FROM reservations WHERE job=? AND session=?', (job_id, sid))

    def confirm_exit(self, sid: str, job_id: str, facts: Mapping[str, object]) -> None:
        '''原子地记录已核实的退出事实和归还名额。例如回收后可据此核对原作业。'''
        keys = ('status', 'started_at', 'finished_at', 'exit_code', 'process_group_exited',
                'termination_reason', 'output_complete', 'binding_generation')
        terminal = {k: facts[k] for k in keys if k in facts}
        with self.transaction() as db:
            db.execute(
                "INSERT INTO job_facts VALUES(?,?,?) ON CONFLICT(job) DO UPDATE SET "
                "terminal=excluded.terminal WHERE job_facts.session=excluded.session AND "
                "json_extract(job_facts.terminal,'$.status')='state_unknown'",
                (job_id, sid, document(terminal)),
            )
            db.execute('DELETE FROM reservations WHERE job=? AND session=?', (job_id, sid))

    def terminal(self, sid: str, job_id: str) -> dict[str, object] | None:
        '''仅取对应绑定已核实的历史终态。例如进程组回收后为暂停续聊核对旧回执。'''
        with self.lock:
            row = self.db.execute('SELECT terminal FROM job_facts WHERE job=? AND session=?',
                                  (job_id, sid)).fetchone()
        return {'job_id': job_id, **json.loads(row[0])} if row else None

    def close(self) -> None:
        '''释放数据库及宿主所有权。例如管理器中止服务后 journal.close()。'''
        with self.lock:
            self.db.close()
            self.owner.close()
