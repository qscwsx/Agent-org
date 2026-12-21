'''等待作业并释放执行名额。推迟求值参数注解，让每个宿主按自己的配置生成等待限制。'''

from __future__ import annotations

from typing import Annotated, Literal

from agent_org.harness import configuration as cfg
from ..arguments import Invoke, JobNumber, Reply


# 宿主调用示例：wait_job([1], 'all', invoke=run, auth=sid) 返回等待结果。
def wait_job(
    job_ids: Annotated[list[JobNumber], {
        'minItems': 1, 'uniqueItems': True, 'description': '本 Agent 要等待的作业短编号列表。',
    }],
    wait_mode: Annotated[Literal['all', 'any'], {
        'description': 'all 等全部结束，any 等任一个结束。有待答交互、静默事件或异常可提前返回。',
    }],
    wait_timeout_ms: Annotated[int | None, {
        'minimum': 1, 'maximum': cfg.JOB_MAX_WAIT_MS,
        'description': f'单次等待期限（毫秒），默认 {cfg.JOB_DEFAULT_WAIT_MS}。到期后作业继续运行。',
    }] = None,
    *,
    invoke: Invoke,
    auth: str | None,
) -> Reply:
    '''有限等待已有作业并释放 Agent 执行名额。返回解除原因及各作业的当前结果。'''
    return invoke('wait_job', {
        'job_ids': job_ids, 'wait_mode': wait_mode, 'wait_timeout_ms': wait_timeout_ms,
    }, auth=auth)
