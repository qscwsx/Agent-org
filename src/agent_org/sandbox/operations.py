"""向工具提供受限的沙箱操作。只有当前调用能使用绑定，权限由沙箱会话核验。"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Literal, ParamSpec, TypeAlias

Reply: TypeAlias = dict[str, object]
_Request: TypeAlias = Callable[[str, dict[str, object]], Reply]
_current: ContextVar[_Request | None] = ContextVar('sandbox_request', default=None)
_permissions: dict[str, str] = {}
_P = ParamSpec('_P')


def permission_for(action: str) -> str | None:
    """查询已声明的沙箱动作。例如 permission_for('read_file') 返回 fs.read。"""
    return _permissions.get(action)


@contextmanager
def _bind(request: _Request) -> Iterator[None]:
    """仅在工具函数执行期间提供 request，退出时恢复外层入口。"""
    token = _current.set(request)
    try:
        yield
    finally:
        _current.reset(token)


def _operation(permission: str) -> Callable[[Callable[_P, Reply]], Callable[_P, Reply]]:
    """把参数构造函数发布为受控接口。动作标识取自接口，和上层工具名称无关。"""
    def expose(fields: Callable[_P, Reply]) -> Callable[_P, Reply]:
        action = fields.__name__
        _permissions[action] = permission

        @wraps(fields)
        def request(*args: _P.args, **kwargs: _P.kwargs) -> Reply:
            send = _current.get()
            if send is None:
                raise RuntimeError('沙箱操作只能在已绑定的工具调用内执行')
            return send(action, fields(*args, **kwargs))

        return request

    return expose


@_operation('fs.read')
def read_file(path: str, offset: int = 0, max_bytes: int | None = None) -> Reply:
    """从 path 的 offset 字节处读取，默认从头按配置分页。例如 read_file('报价.txt')。"""
    return {'path': path, 'offset': offset, 'max_bytes': max_bytes}


@_operation('fs.write')
def write_file(path: str, content: str) -> Reply:
    """按已确认的版本发布完整正文。例如 write_file('报价.txt', '含税') 返回写入状态。"""
    return {'path': path, 'content': content}


@_operation('command.run')
def powershell(
    command: str, yield_time_ms: int, timeout_ms: int, cwd: str | None = None,
    no_change_timeout_seconds: float | None = None,
) -> Reply:
    """启动 command，按毫秒指定前台等待和总期限。cwd 和静默秒数默认沿用绑定与配置。

    例如 powershell('Get-Date', 0, 1000) 返回作业短编号和状态。
    """
    return {
        'command': command, 'cwd': cwd, 'yield_time_ms': yield_time_ms,
        'timeout_ms': timeout_ms, 'no_change_timeout_seconds': no_change_timeout_seconds,
    }


@_operation('command.control')
def list_jobs() -> Reply:
    """列出本代作业。例如 list_jobs() 返回含 jobs 的回执。"""
    return {}


@_operation('command.control')
def read_job_output(job_id: int, cursor: int | None = None) -> Reply:
    """从字符游标 cursor 续读。例如 read_job_output(1) 默认从已送达位置开始。"""
    return {'job_id': job_id, 'cursor': cursor}


@_operation('command.control')
def wait_job(
    job_ids: list[int], wait_mode: Literal['all', 'any'], wait_timeout_ms: int | None = None,
) -> Reply:
    """等待全部或任一作业。例如 wait_job([1], 'all') 用默认毫秒期限返回状态。"""
    return {'job_ids': job_ids, 'wait_mode': wait_mode, 'wait_timeout_ms': wait_timeout_ms}


@_operation('command.control')
def cancel_job(job_id: int) -> Reply:
    """请求终止指定作业。例如 cancel_job(1) 返回终止状态。"""
    return {'job_id': job_id}


@_operation('command.input')
def write_stdin(job_id: int, input: str, interaction_id: int | None = None) -> Reply:
    """提交原始文本，可选 interaction_id 限定答复。例如 write_stdin(1, '确认')。"""
    return {'job_id': job_id, 'input': input, 'interaction_id': interaction_id}
