'''为绑定、工作区授权、受管文件及 Harness 回执打开同一宿主私有数据库。'''
from pathlib import Path
import sqlite3

from agent_org.harness import configuration


def connect(state_directory: Path) -> sqlite3.Connection:
    '''打开独立连接，调用方负责提交及关闭。例如 with closing(connect(private_dir)) as db。

    写入使用短事务并等待已有写者。沙箱不将进程句柄或工作文件复制到该库。
    '''
    state_directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(
        state_directory / 'sandbox.sqlite3', check_same_thread=False, isolation_level='IMMEDIATE',
        timeout=configuration.SANDBOX_DB_BUSY_TIMEOUT_SECONDS,
    )
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA synchronous=FULL')
    return db
