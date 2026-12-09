'''Agent-org 的运行参数。时间单位为秒，输出上限的单位为 token。'''
import math
import os
from pathlib import Path
import tomllib


# 单次 run 的模型轮数；None 沿用参考实现，直到任务结束或被取消。
MAX_MODEL_STEPS = None
# 首次请求失败后允许追加的请求数。兼容旧环境变量时，ATTEMPTS 包含首次请求。
MODEL_MAX_RETRIES = 2
STREAM_RETRY_DELAYS = (1.0, 3.0)
MAX_RETRY_AFTER_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 300.0
FIRST_CHUNK_TIMEOUT = 30.0
IDLE_CHUNK_TIMEOUT = 15.0
STREAM_CLOSE_TIMEOUT = 5.0
# 模型流有界队列的片段数、同步取消检查和异步背压重试间隔（秒）。
STREAM_QUEUE_CHUNKS: int = 8
STREAM_CANCEL_CHECK_SECONDS: float = 0.05
STREAM_BACKPRESSURE_RETRY_SECONDS: float = 0.01

# None 表示沿用供应商默认值。Messages 协议要求显式给出输出上限。
MAX_OUTPUT_TOKENS = None
MESSAGES_MAX_OUTPUT_TOKENS = 8192
SAMPLING_TEMPERATURE = None
CONTEXT_NEAR_LIMIT_RATIO = 0.9
# 截图请求的字节上限（不含上限）、单边像素上限及通用投影的图片数。
SCREENSHOT_MAX_BYTES: int = 5_000_000
SCREENSHOT_MAX_DIMENSION: int = 6000
SCREENSHOT_MAX_REQUEST_IMAGES: int | None = 50
# 既有协议适配器由对应供应商限制一次请求的图片数量。
PROTOCOL_MAX_REQUEST_IMAGES: int | None = None

# 同名工具连续被拒绝的轮数，以及不同工具注册方式的默认并发数。
TOOL_FORMAT_RETRY_LIMIT = 3
PLUGIN_TOOL_WORKERS = 3
EXPLICIT_TOOL_WORKERS = 1
CONTROL_TOOL_WORKERS = 2
EXECUTION_MAX_ACTIVE = 3
# 文件观测表的每会话容量（条）；达到上限后按最近使用顺序回收。
FILE_OBSERVATION_MAX_ENTRIES_PER_SESSION: int = 4096
# 文件读取的默认页、单页字节上限，以及等待文件锁时检查取消的秒数。
FILE_READ_PAGE_BYTES: int = 16_384
FILE_READ_MAX_BYTES: int = 1_048_576
FILE_LOCK_CANCEL_CHECK_SECONDS: float = 0.05

# Agent 的执行名额与仍占用 Windows 进程组的命令名额分别计算。
MAX_ACTIVE_AGENTS: int = 4
MAX_RUNNING_JOBS: int = 8
MAX_JOBS_PER_SESSION: int = 4
INTERACTION_REMINDER_INTERVAL_ROUNDS: int = 3

# 启动的两个期限由调用方填写。只有 wait_job 和无输出观测有缺省策略。
JOB_MAX_YIELD_MS: int = 60_000
JOB_MAX_TIMEOUT_MS: int = 86_400_000
JOB_MAX_WAIT_MS: int = 600_000
JOB_DEFAULT_WAIT_MS: int = 30_000
JOB_NO_CHANGE_ENABLED: bool = True
JOB_MAX_NO_CHANGE_SECONDS: int = 3600
JOB_DEFAULT_NO_CHANGE_SECONDS: float | None = None
JOB_PROBE_TIMEOUT_MS: int = 10_000
JOB_CLEANUP_TIMEOUT_SECONDS: float = 5.0
SESSION_DRAIN_TIMEOUT_SECONDS: float = 10.0
APPROVAL_TIMEOUT_SECONDS: float = 300.0
# 同一宿主的不同 SQLite 连接竞争写锁时最多等待的秒数。
SANDBOX_DB_BUSY_TIMEOUT_SECONDS: float = 5.0

# 两个输出流共享字符预算。达到上限时继续排空管道，仅淘汰旧字符。
JOB_OUTPUT_MAX_CHARS: int = 262_144
JOB_OUTPUT_PAGE_CHARS: int = 8000
JOB_COMMAND_SUMMARY_CHARS: int = 160
JOB_OUTPUT_READ_BYTES: int = 65_536
JOB_INTERACTION_MAX_BYTES: int = 65_536
JOB_COMPLETED_MAX_ENTRIES: int = 128
JOB_COMPLETED_TTL_SECONDS: float = 3600.0

# 私有诊断日志的轮转字节数、备份数、单条记录与预览预算。
LOG_ROTATION_BYTES: int = 8 * 1024 * 1024
LOG_BACKUP_COUNT: int = 4
LOG_MIN_ROTATION_BYTES: int = 1024
LOG_MAX_BACKUP_COUNT: int = 32
LOG_RECORD_BYTES: int = 65_536
LOG_PREVIEW_CHARS: int = 512
LOG_PREVIEW_DEPTH: int = 5
LOG_PREVIEW_FIELDS: int = 16
LOG_PREVIEW_ITEMS: int = 4
LOG_REASON_CHARS: int = 1024
LOG_EXCEPTION_CHARS: int = 2048
LOG_TRACEBACK_CHARS: int = 16_000
# MCP 建连及完整目录发现的总期限，以及单次远端业务调用的期限（秒）。
MCP_DISCOVERY_TIMEOUT_SECONDS: float = 15.0
MCP_CALL_TIMEOUT_SECONDS: float = 60.0


SANDBOX_CONFIG_PATH: Path = Path(__file__).resolve().parents[3] / 'config' / 'sandbox.toml'


def sandbox_process_environment() -> dict[str, str]:
    '''按部署配置返回新作业的环境副本。示例：env = sandbox_process_environment()。

    已有部署未提供配置文件时沿用完整继承。配置文件存在时核对继承模式，
    字段缺失或模式不受支持会在创建子进程前报错。
    '''
    try:
        with SANDBOX_CONFIG_PATH.open('rb') as stream:
            settings = tomllib.load(stream)
    except FileNotFoundError:
        return os.environ.copy()
    try:
        mode = settings['sandbox']['environment']['inherit']
    except (KeyError, TypeError) as exc:
        raise ValueError('sandbox.toml 需要设置 sandbox.environment.inherit = "all"') from exc
    if mode != 'all':
        raise ValueError('sandbox.environment.inherit 当前仅支持 "all"')
    return os.environ.copy()


def _value(name, alias=None):
    value = os.getenv(name)
    if value is None and alias:
        value = os.getenv(alias)
    return value.strip() if value is not None else None


def env_int(name, default, *, minimum=1, maximum=None, alias=None):
    raw = _value(name, alias)
    try:
        value = default if raw in (None, '') else int(raw)
        if type(value) is not int or value < minimum or maximum is not None and value > maximum:
            raise ValueError()
        return value
    except (ValueError, TypeError) as exc:
        raise ValueError(f'{name} must be an integer >= {minimum}'
                         + (f' and <= {maximum}' if maximum is not None else '')) from exc


def env_optional_int(name, default=None, *, minimum=1):
    raw = _value(name)
    if raw == '' or raw is None and default is None:
        return None
    return env_int(name, default, minimum=minimum)


def env_seconds(name, default, *, maximum=None, alias=None, allow_zero=False):
    raw = _value(name, alias)
    try:
        value = float(default if raw in (None, '') else raw)
        if (not math.isfinite(value) or value < 0 or not allow_zero and value == 0
                or maximum is not None and value > maximum):
            raise ValueError()
        return value
    except (ValueError, TypeError) as exc:
        raise ValueError(f'{name} must be finite seconds {">=" if allow_zero else ">"} 0'
                         + (f' and <= {maximum}' if maximum is not None else '')) from exc


def env_delays(name, default):
    raw = _value(name)
    try:
        result = tuple(default) if raw in (None, '') else tuple(float(part.strip()) for part in raw.split(','))
        if not result or any(not math.isfinite(value) or value < 0 for value in result):
            raise ValueError()
        return result
    except (ValueError, TypeError) as exc:
        raise ValueError(f'{name} must be comma-separated finite seconds >= 0') from exc


def env_optional_seconds(name):
    if _value(name) in (None, ''):
        return None
    return env_seconds(name, 0, allow_zero=True)
