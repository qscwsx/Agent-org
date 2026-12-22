'''请求终止本 Agent 的作业，返回已确认的状态。'''

from agent_org.sandbox import operations as sandbox
from ...decorators import tool
from ..arguments import JobNumber, Reply


# 已绑定的工具调用示例：cancel_job(1) 返回终止状态。
@tool(backend="sandbox")
def cancel_job(job_id: JobNumber) -> Reply:
    '''请求终止本 Agent 的作业，返回已确认的状态。停止中或退出待确认时仍可查询。'''
    return sandbox.cancel_job(job_id)
