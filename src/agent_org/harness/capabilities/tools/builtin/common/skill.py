'''按当前 Worker 目录中的完整 Skill ID 读取正文。'''

from typing import Annotated

from agent_org.harness.capabilities.tools.adapter import WorkerToolState
from agent_org.harness.capabilities.tools.contracts import worker_tool


# 模型调用示例：skill(query="quote") 返回报价流程正文。
@worker_tool
def skill(
    query: Annotated[str, {"description": "填写当前 Skill 目录中的完整 ID。"}],
    *,
    state: WorkerToolState,
) -> str:
    '''按 ID 读取指定 Skill 的完整正文并启用其已授权的配套工具。'''
    return state.read_skill(query.strip())


# 适配器用此标记识别加载入口，并在插件停用时同步更新目录。
skill.loads_skills = True
