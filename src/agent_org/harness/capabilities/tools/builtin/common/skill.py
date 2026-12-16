'''按当前会话技能目录中的准确名称加载完整操作指引。'''

from typing import Annotated

from agent_org.harness.capabilities.tools.adapter import WorkerToolState
from agent_org.harness.capabilities.tools.contracts import worker_tool


# 模型调用示例：skill(name="quote") 返回报价流程正文。
@worker_tool
def skill(
    name: Annotated[str, {
        "description": "当前可用技能目录中的准确名称。",
        "pattern": r"\S",
    }],
    *,
    state: WorkerToolState,
) -> str:
    '''加载技能的完整操作指引。任务明确点名或明显匹配当前会话目录中的技能时，先调用此工具，再执行任务。'''
    return state.read_skill(name, include_location=True)


# 用途扩展根据此标记保留技能加载工具的单参数接口。
skill.loads_skills = True
