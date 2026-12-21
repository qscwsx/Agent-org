'''列出当前绑定下本 Agent 可访问的作业，返回短编号、命令摘要、运行状态与交互状态。'''

from ..arguments import Invoke, Reply


# 宿主调用示例：list_jobs(invoke=run, auth=sid) 返回当前会话的作业列表。
def list_jobs(*, invoke: Invoke, auth: str | None) -> Reply:
    '''列出当前绑定下本 Agent 可访问的作业，返回短编号、命令摘要、运行状态与交互状态。'''
    return invoke('list_jobs', {}, auth=auth)
