'''列出当前绑定下本 Agent 可访问的作业，返回短编号、命令摘要、运行状态与交互状态。'''

from agent_org.sandbox import operations as sandbox
from ...decorators import tool
from ..arguments import Reply


# 已绑定的工具调用示例：list_jobs() 返回当前会话的作业列表。
@tool(backend="sandbox")
def list_jobs() -> Reply:
    '''列出当前绑定下本 Agent 可访问的作业，返回短编号、命令摘要、运行状态与交互状态。'''
    return sandbox.list_jobs()
