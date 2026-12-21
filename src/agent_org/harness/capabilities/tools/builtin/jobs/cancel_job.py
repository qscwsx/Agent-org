'''请求终止本 Agent 的作业，返回已确认的状态。'''

from ..arguments import Invoke, JobNumber, Reply


# 宿主调用示例：cancel_job(1, invoke=run, auth=sid) 返回终止状态。
def cancel_job(job_id: JobNumber, *, invoke: Invoke, auth: str | None) -> Reply:
    '''请求终止本 Agent 的作业，返回已确认的状态。停止中或退出待确认时仍可查询。'''
    return invoke('cancel_job', {'job_id': job_id}, auth=auth)
