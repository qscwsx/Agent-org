'''向仍在运行的作业写入一次输入。'''

from typing import Annotated

from agent_org.sandbox import operations as sandbox
from ...decorators import tool
from ..arguments import InteractionNumber, JobNumber, Reply


# 已绑定的工具调用示例：write_stdin(1, '确认') 返回输入回执。
@tool(backend="sandbox")
def write_stdin(
    job_id: JobNumber,
    input: Annotated[str, {'description': '要写入原进程的原始文本，需要换行时在文本中带上换行。'}],
    interaction_id: InteractionNumber = None,
) -> Reply:
    '''向仍在运行的作业写入一次输入。可限定明确交互编号。提交结果待确认时请先核对作业状态。'''
    return sandbox.write_stdin(job_id, input, interaction_id)
