'''列出当前 Worker 的 Skill，按完整 ID 读取正文。'''

from typing import Annotated

from agent_org.harness.capabilities.tools.adapter import WorkerToolState
from agent_org.harness.capabilities.tools.contracts import worker_tool


# 模型调用示例：skill(query="list all") 返回当前 Worker 可读的 Skill 目录。
@worker_tool
def skill(
    query: Annotated[str, {"description": "填 list all 列目录，或填目录中的完整 Skill ID。"}],
    *,
    state: WorkerToolState,
) -> list[dict[str, str]] | str:
    '''列出当前会话可用的 Skill，或返回指定 Skill 的完整正文并启用其已授权工具。'''
    if " ".join(query.split()).casefold() == "list all":
        return state.get_skill_descriptions()
    return state.read_skill(query.strip())


# 适配器用此标记识别加载入口，并在插件停用时同步更新目录。
skill.loads_skills = True
