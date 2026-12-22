'''读取原作业的增量输出、状态和交互。'''

from typing import Annotated

from agent_org.sandbox import operations as sandbox
from ...decorators import tool
from ..arguments import JobNumber, Reply


# 已绑定的工具调用示例：read_job_output(1) 续读作业 1 的输出。
@tool(backend="sandbox")
def read_job_output(
    job_id: JobNumber,
    cursor: Annotated[int | None, {
        'minimum': 0, 'description': '输出页起始游标，省略时从本 Agent 上次已收到的位置读取。',
    }] = None,
) -> Reply:
    '''读取原作业的增量输出、状态和交互。返回下一游标；缓存已淘汰的部分会标出缺失范围。'''
    return sandbox.read_job_output(job_id, cursor)
