'''Agent-org 的运行参数。时间单位为秒，输出上限的单位为 token。'''
import math
import os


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

# None 表示沿用供应商默认值。Messages 协议要求显式给出输出上限。
MAX_OUTPUT_TOKENS = None
MESSAGES_MAX_OUTPUT_TOKENS = 8192
SAMPLING_TEMPERATURE = None
CONTEXT_NEAR_LIMIT_RATIO = 0.9

# 同名工具连续被拒绝的轮数，以及不同工具注册方式的默认并发数。
TOOL_FORMAT_RETRY_LIMIT = 3
PLUGIN_TOOL_WORKERS = 3
EXPLICIT_TOOL_WORKERS = 1
CONTROL_TOOL_WORKERS = 2
EXECUTION_MAX_ACTIVE = 3
# 文件观测表的每会话容量（条）；达到上限后按最近使用顺序回收。
FILE_OBSERVATION_MAX_ENTRIES_PER_SESSION: int = 4096
# MCP 建连及完整目录发现的总期限，以及单次远端业务调用的期限（秒）。
MCP_DISCOVERY_TIMEOUT_SECONDS: float = 15.0
MCP_CALL_TIMEOUT_SECONDS: float = 60.0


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
