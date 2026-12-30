'''按当前会话技能目录中的准确名称加载完整操作指引。'''

from typing import Annotated

from ...contracts import SkillRequest


# 模型调用示例：skill(name="quote") 返回报价流程正文。
def skill(
    name: Annotated[str, {
        "description": "当前可用技能目录中的准确名称。",
        "pattern": r"\S",
    }],
) -> SkillRequest:
    '''加载技能的完整操作指引。任务明确点名或明显匹配当前会话目录中的技能时，先调用此工具，再执行任务。'''
    return SkillRequest(name)


# 用途扩展根据此标记保留技能加载工具的单参数接口。
skill.loads_skills = True
