'''向仍在运行的作业写入一次输入。'''

from typing import Annotated

from ..arguments import InteractionNumber, Invoke, JobNumber, Reply


# 宿主调用示例：write_stdin(1, '确认', invoke=run, auth=sid) 返回输入回执。
def write_stdin(
    job_id: JobNumber,
    input: Annotated[str, {'description': '要写入原进程的原始文本，需要换行时在文本中带上换行。'}],
    interaction_id: InteractionNumber = None,
    *,
    invoke: Invoke,
    auth: str | None,
) -> Reply:
    '''向仍在运行的作业写入一次输入。可限定明确交互编号。提交结果待确认时请先核对作业状态。'''
    return invoke('write_stdin', {
        'job_id': job_id, 'input': input, 'interaction_id': interaction_id,
    }, auth=auth)
