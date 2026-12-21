'''启动 PowerShell 作业。推迟求值参数注解，让每个宿主按自己的配置生成超时限制。'''

from __future__ import annotations

from typing import Annotated

from agent_org.harness import configuration as cfg
from ..arguments import Invoke, Reply


# 宿主调用示例：powershell('Get-Date', 0, 1000, invoke=run, auth=sid) 返回作业状态。
def powershell(
    command: Annotated[str, {'minLength': 1, 'description': '交给本机会话执行的原始 PowerShell 脚本。'}],
    yield_time_ms: Annotated[int, {
        'minimum': 0, 'maximum': cfg.JOB_MAX_YIELD_MS,
        'description': '本次前台等待的毫秒数，必填。到期后同一作业继续运行。',
    }],
    timeout_ms: Annotated[int, {
        'minimum': 1, 'maximum': cfg.JOB_MAX_TIMEOUT_MS,
        'description': '从实际启动计算的硬期限，单位毫秒，必填。到期请求终止进程组。',
    }],
    cwd: Annotated[str | None, {
        'minLength': 1, 'description': '工作目录，省略时用当前会话的目录。',
    }] = None,
    no_change_timeout_seconds: Annotated[float | None, {
        'exclusiveMinimum': 0, 'maximum': cfg.JOB_MAX_NO_CHANGE_SECONDS,
        'description': '可选。连续无新增进程输出时提前返回的秒数，省略时使用宿主策略。',
    }] = None,
    *,
    invoke: Invoke,
    auth: str | None,
) -> Reply:
    '''启动一次独立的 PowerShell 作业，返回短编号、状态、有界输出与返回原因。可通过编号续读或输入。'''
    return invoke('powershell', {
        'command': command,
        'cwd': cwd,
        'yield_time_ms': yield_time_ms,
        'timeout_ms': timeout_ms,
        'no_change_timeout_seconds': no_change_timeout_seconds,
    }, auth=auth)
