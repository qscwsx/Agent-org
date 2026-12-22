'''持久保存 Agent 短编号、原调用回执和已送达输出区间，支持暂停或重启后对账。'''
from __future__ import annotations

import json
import sqlite3
from hashlib import sha256
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from time import time

from agent_org.sandbox.contracts import SandboxError
from agent_org.sandbox.storage import connect


def result_digest(value: object) -> str:
    '''校验供应商收件中完整工具正文的完整性。示例：截断过的读取与完整结果的摘要不同。'''
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return sha256(encoded.encode('utf-8')).hexdigest()


def original_result(row: sqlite3.Row) -> bool:
    """仅完整转交的操作回执可以确认文件版本、推进游标或附加作业状态。"""
    return row['business_digest'] is not None and row['business_digest'] == row['digest']


def result_pages(result: Mapping[str, object]) -> list[dict[str, object]]:
    '''列出单作业或多作业结果里的快照。示例：result_pages({'jobs': [...]})。'''
    jobs = result.get('jobs')
    if isinstance(jobs, list):
        return [job for job in jobs if isinstance(job, dict)]
    return [dict(result)] if 'job_id' in result else []


def quiet_generation(page: Mapping[str, object]) -> int | None:
    '''只识别仍有效的静默代次。示例：已产生新输出时返回 None。'''
    generation = page.get('output_generation')
    quiet = page.get('last_no_change_notified_generation')
    if (type(generation) is int and quiet == generation
            and str(page.get('status', '')).lower() == 'running'):
        return generation
    return None


class DeliveryLedger:
    '''当前绑定在宿主私有数据库内的投递记录。示例：ledger.local_id('job', internal_id)。'''

    def __init__(
        self, directory: Path, agent_id: str, session_id: str, generation: int,
        *, project: str, task: str,
    ) -> None:
        '''按宿主目录打开记录。例如 DeliveryLedger(private, '复核', sid, 1, project='采购', task='报价')。'''
        self.directory = directory
        self.agent = agent_id
        self.session = session_id
        self.generation = generation
        self.task_scope = json.dumps([project, task], ensure_ascii=False)
        with closing(connect(directory)) as db, db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS harness_objects (
                    agent TEXT, kind TEXT, local INTEGER, internal TEXT, session TEXT,
                    generation INTEGER, created REAL, active INTEGER DEFAULT 1,
                    cursor INTEGER DEFAULT 0, quiet INTEGER DEFAULT -1, published INTEGER DEFAULT 0,
                    first_round INTEGER, last_round INTEGER, notifications INTEGER DEFAULT 0,
                    PRIMARY KEY (agent,kind,local), UNIQUE(agent,kind,session,internal)
                );
                CREATE TABLE IF NOT EXISTS harness_pages (
                    agent TEXT, job INTEGER, start INTEGER, end INTEGER,
                    PRIMARY KEY(agent,job,start,end)
                );
                CREATE TABLE IF NOT EXISTS harness_receipts (
                    agent TEXT, session TEXT, generation INTEGER, call TEXT, tool TEXT,
                    action TEXT, business_digest TEXT,
                    result TEXT, digest TEXT, observed REAL, acknowledged INTEGER DEFAULT 0,
                    resume INTEGER DEFAULT 0, live INTEGER DEFAULT 1, task_scope TEXT NOT NULL,
                    PRIMARY KEY(agent,session,call)
                );
                CREATE INDEX IF NOT EXISTS harness_receipts_pending ON harness_receipts(agent,acknowledged,resume);
                CREATE TABLE IF NOT EXISTS harness_batches (
                    agent TEXT, session TEXT, calls TEXT, PRIMARY KEY(agent,session,calls)
                );
                CREATE TABLE IF NOT EXISTS harness_user_messages (
                    id INTEGER PRIMARY KEY, agent TEXT, task_scope TEXT NOT NULL,
                    content TEXT, delivered INTEGER DEFAULT 0
                );
            """)
            self._upgrade_receipts(db)

    @staticmethod
    def _upgrade_receipts(db: sqlite3.Connection) -> None:
        """旧表只记录操作内容，无法证明工具原样返回。保留历史，但禁止将其当作业务结果补送。"""
        columns = {row['name'] for row in db.execute('PRAGMA table_info(harness_receipts)')}
        if 'action' not in columns:
            db.execute('ALTER TABLE harness_receipts ADD COLUMN action TEXT')
            db.execute('UPDATE harness_receipts SET action=tool')
        if 'business_digest' not in columns:
            db.execute('ALTER TABLE harness_receipts ADD COLUMN business_digest TEXT')
            db.execute('UPDATE harness_receipts SET resume=0 WHERE resume=1')
        objects = {row['name'] for row in db.execute('PRAGMA table_info(harness_objects)')}
        if 'published' not in objects:
            db.execute('ALTER TABLE harness_objects ADD COLUMN published INTEGER DEFAULT 0')

    @staticmethod
    def expire_restarted_bindings(state_directory: Path) -> None:
        '''宿主独占状态目录后作废旧执行对象，保留编号与待交付回执。例如在 _recover 开头调用。'''
        with closing(connect(state_directory)) as db, db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='harness_objects'"
            ).fetchone():
                return
            db.execute('UPDATE harness_objects SET active=0 WHERE active=1')
            DeliveryLedger._upgrade_receipts(db)
            # 原启动可能恰在生成回执后失去宿主。重新进入会话时用同一回执补送历史。
            db.execute(
                'UPDATE harness_receipts SET live=0,resume=CASE WHEN acknowledged=0 '
                "AND business_digest IS NOT NULL AND result IS NOT NULL "
                "AND action IN ('powershell','wait_job') "
                'THEN 1 ELSE resume END '
                'WHERE live=1',
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        '''把短编号分配和同一回执的所有变更串行提交。示例：with ledger.transaction() as db: ...。'''
        with closing(connect(self.directory)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    def local_id(self, kind: str, internal: str, *, live: bool = True) -> int:
        '''取得短编号，同一 Agent 各种对象独立递增。示例：local_id('job', job_id) 返回 1。'''
        with self.transaction() as db:
            row = db.execute(
                'SELECT local FROM harness_objects WHERE agent=? AND kind=? AND session=? AND internal=?',
                (self.agent, kind, self.session, internal),
            ).fetchone()
            if row:
                return row['local']
            number = db.execute(
                'SELECT COALESCE(MAX(local),0)+1 FROM harness_objects WHERE agent=? AND kind=?',
                (self.agent, kind),
            ).fetchone()[0]
            db.execute(
                'INSERT INTO harness_objects(agent,kind,local,internal,session,generation,created,active) '
                'VALUES (?,?,?,?,?,?,?,?)',
                (self.agent, kind, number, internal, self.session, self.generation, time(), live),
            )
            return number

    def resolve(self, kind: str, number: int) -> sqlite3.Row:
        '''检查归属和代次，返回内部引用与已送达位置。示例：resolve('job', 1)['internal']。'''
        with self.transaction() as db:
            row = db.execute(
                'SELECT * FROM harness_objects WHERE agent=? AND kind=? AND local=? AND session=? '
                'AND generation=? AND active=1',
                (self.agent, kind, number, self.session, self.generation),
            ).fetchone()
        if row is None:
            raise LookupError('该短编号在此 Agent 的当前权限绑定中无效。')
        return row

    def historical_job(self, session: str, number: int) -> str | None:
        '''仅为展示查找历史编号对应的内部作业。示例：取得引用后只能交给 historical_status。'''
        with self.transaction() as db:
            row = db.execute(
                "SELECT internal FROM harness_objects WHERE agent=? AND session=? AND kind='job' AND local=?",
                (self.agent, session, number),
            ).fetchone()
            return row['internal'] if row else None

    def active_jobs(self) -> set[str]:
        '''恢复事件订阅候选。示例：重接当前绑定时调用 active_jobs()。'''
        with self.transaction() as db:
            return {row[0] for row in db.execute(
                "SELECT internal FROM harness_objects WHERE agent=? AND session=? "
                "AND kind='job' AND active=1 AND published=1",
                (self.agent, self.session),
            )}

    def invalidate(self) -> None:
        '''使旧编号失效并保留分配上界。示例：关闭此会话后 ledger.invalidate()。'''
        with self.transaction() as db:
            db.execute('UPDATE harness_objects SET active=0 WHERE agent=? AND session=?',
                       (self.agent, self.session))

    def begin(self, call: str, tool: str, action: str | None = None) -> None:
        """登记外层工具与实际动作。恢复旧调用时默认同名。例如 begin(cid, '文档', 'read_file')。"""
        if action is None:
            action = tool
        with self.transaction() as db:
            inserted = db.execute(
                'INSERT OR IGNORE INTO harness_receipts'
                '(agent,session,generation,call,tool,task_scope,action) VALUES(?,?,?,?,?,?,?)',
                (self.agent, self.session, self.generation, call, tool, self.task_scope, action),
            ).rowcount
            if not inserted:
                previous = db.execute(
                    'SELECT tool, action FROM harness_receipts '
                    'WHERE agent=? AND session=? AND call=?',
                    (self.agent, self.session, call),
                ).fetchone()
                if tuple(previous) != (tool, action):
                    raise SandboxError('REQUEST_CONFLICT', '本次调用号已用于其他工具或操作')

    def result(self, call: str, reply: object, *, operation_digest: str, resume: bool) -> None:
        """按 call 保存工具最终返回的 reply，另存工具加工前的 operation_digest。

        例如 result(cid, {'passed': True}, operation_digest=digest, resume=True)
        只补送检查结果。原始操作的执行状态由沙箱自己的账本负责。
        """
        business_digest = result_digest(reply)
        with self.transaction() as db:
            changed = db.execute(
                "UPDATE harness_receipts SET result=CASE WHEN action IN ('powershell','wait_job') "
                "THEN ? ELSE NULL END, "
                'digest=?,business_digest=?,observed=?,resume=? '
                'WHERE agent=? AND session=? AND call=? AND digest IS NULL',
                (json.dumps(reply, ensure_ascii=False), operation_digest, business_digest,
                 time(), resume, self.agent, self.session, call),
            ).rowcount
            if changed and operation_digest == business_digest and isinstance(reply, dict):
                # 短编号在执行中就已分配，只有工具原样返回的作业允许自动提醒。
                for page in result_pages(reply):
                    if type(page.get('job_id')) is int:
                        db.execute(
                            "UPDATE harness_objects SET published=1 WHERE agent=? AND session=? "
                            "AND kind='job' AND local=? AND active=1",
                            (self.agent, self.session, page['job_id']),
                        )

    def find_call(self, call: str) -> sqlite3.Row | None:
        '''定位未配对原调用，可读旧代次历史。示例：find_call(tool_call_id)。'''
        with self.transaction() as db:
            return db.execute(
                'SELECT * FROM harness_receipts WHERE agent=? AND task_scope=? AND call=? '
                'ORDER BY generation DESC LIMIT 1', (self.agent, self.task_scope, call),
            ).fetchone()

    def interrupted(self) -> None:
        '''记录恰在结束与发送之间暂停的原工具结果。示例：回合退出时 ledger.interrupted()。'''
        with self.transaction() as db:
            db.execute(
                "UPDATE harness_receipts SET resume=1 WHERE agent=? AND session=? AND "
                "acknowledged=0 AND business_digest IS NOT NULL AND result IS NOT NULL "
                "AND action IN ('powershell','wait_job')",
                (self.agent, self.session),
            )

    def pending(self, *, resume: bool = False) -> list[sqlite3.Row]:
        '''查询待确认的公开回执，续聊时可取旧绑定的历史。示例：pending(resume=True)。'''
        with self.transaction() as db:
            if resume:
                return db.execute(
                    'SELECT * FROM harness_receipts WHERE agent=? AND task_scope=? AND resume=1 '
                    'AND business_digest IS NOT NULL AND result IS NOT NULL '
                    'ORDER BY observed,rowid',
                    (self.agent, self.task_scope),
                ).fetchall()
            return db.execute(
                'SELECT * FROM harness_receipts WHERE agent=? AND session=? AND acknowledged=0 '
                'AND business_digest IS NOT NULL ORDER BY rowid',
                (self.agent, self.session),
            ).fetchall()

    def finish_batch(self, calls: Sequence[str]) -> None:
        '''整批调用只计一轮。示例：finish_batch([id1, id2])，重试不增加轮数。'''
        with self.transaction() as db:
            db.execute('INSERT OR IGNORE INTO harness_batches VALUES(?,?,?)',
                       (self.agent, self.session, json.dumps(list(calls))))

    def round(self) -> int:
        '''读取完整工具批次数。示例：ledger.round() 用于明确交互的提醒间隔。'''
        with self.transaction() as db:
            return db.execute('SELECT COUNT(*) FROM harness_batches WHERE agent=?', (self.agent,)).fetchone()[0]

    def enqueue_user(self, content: str) -> None:
        '''持久保存宿主收到的用户插话。示例：enqueue_user('先看第二份报价')。'''
        with self.transaction() as db:
            db.execute('INSERT INTO harness_user_messages(agent,task_scope,content) VALUES(?,?,?)',
                       (self.agent, self.task_scope, content))

    def user_messages(self) -> list[sqlite3.Row]:
        '''读取按到达顺序排列的用户提示。示例：准备下一请求时调用 user_messages()。'''
        with self.transaction() as db:
            return db.execute(
                'SELECT id,content FROM harness_user_messages WHERE agent=? AND task_scope=? '
                'AND delivered=0 ORDER BY id', (self.agent, self.task_scope),
            ).fetchall()

    def user_received(self, identifier: int) -> None:
        '''按稳定编号确认用户提示。示例：实际请求包含该条提示后调用 user_received(id)。'''
        with self.transaction() as db:
            db.execute('UPDATE harness_user_messages SET delivered=1,content=\'\' WHERE agent=? AND id=?',
                       (self.agent, identifier))

    def _page_received(
        self, db: sqlite3.Connection, page: dict[str, object], batch: int,
    ) -> None:
        '''处理已交付页。示例：区间 [10,20) 先到时，默认游标仍等待 [0,10)。'''
        job = page.get('job_id')
        if type(job) is not int:
            return
        where = (self.agent, self.session, job)
        row = db.execute(
            "SELECT cursor FROM harness_objects WHERE agent=? AND session=? AND local=? "
            "AND kind='job' AND active=1",
            where,
        ).fetchone()
        if row is None:
            return
        cursor = row['cursor']
        start, end = page.get('start_cursor'), page.get('next_cursor')
        if type(start) is int and type(end) is int and ('stdout' in page or 'stderr' in page):
            # 已明确告知的淘汰区间也可前移；主动跳页留下的空洞必须等实际交付。
            missing = page.get('missing_range')
            if isinstance(missing, dict):
                missing = [missing.get('start'), missing.get('end')]
            ranges = [[start, end]]
            if isinstance(missing, (list, tuple)) and len(missing) == 2:
                ranges.append(missing)
            for left, right in ranges:
                if type(left) is int and type(right) is int and 0 <= left < right and right > cursor:
                    db.execute('INSERT OR IGNORE INTO harness_pages VALUES(?,?,?,?)',
                               (self.agent, job, left, right))
            for interval in db.execute(
                'SELECT start,end FROM harness_pages WHERE agent=? AND job=? ORDER BY start',
                (self.agent, job),
            ):
                if interval['start'] > cursor:
                    break
                cursor = max(cursor, interval['end'])
            db.execute('DELETE FROM harness_pages WHERE agent=? AND job=? AND end<=?',
                       (self.agent, job, cursor))
        quiet = quiet_generation(page)
        db.execute(
            "UPDATE harness_objects SET cursor=?,quiet=MAX(quiet,?) WHERE agent=? AND session=? "
            "AND local=? AND kind='job'",
            (cursor, quiet if quiet is not None else -1, *where),
        )
        interaction = page.get('interaction_id')
        if page.get('interaction_required') and isinstance(page.get('prompt'), str) and type(interaction) is int:
            db.execute(
                'UPDATE harness_objects SET first_round=COALESCE(first_round,?),last_round=?,'
                'notifications=notifications+1 WHERE agent=? AND session=? AND local=? '
                "AND kind='interaction' AND (last_round IS NULL OR last_round<>?)",
                (batch, batch, self.agent, self.session, interaction, batch),
            )

    def received(
        self, result: dict[str, object], batch: int, *, call: str | None = None,
        resumed: tuple[str, str] | None = None,
    ) -> None:
        '''原子确认送达并结算短编号对应的页和事件。示例：received(page, 1, call=id)。'''
        with self.transaction() as db:
            if call is not None:
                changed = db.execute(
                    'UPDATE harness_receipts SET acknowledged=1,'
                    'result=CASE WHEN resume=1 THEN result ELSE NULL END WHERE agent=? AND session=? '
                    'AND call=? AND acknowledged=0',
                    (self.agent, self.session, call),
                ).rowcount
                if not changed:
                    return
            if resumed is not None:
                old_session, old_call = resumed
                db.execute('UPDATE harness_receipts SET resume=0, acknowledged=1, result=NULL '
                           'WHERE agent=? AND session=? AND call=?',
                           (self.agent, old_session, old_call))
            for page in result_pages(result):
                self._page_received(db, page, batch)
