'''按当前会话技能目录中的准确名称加载完整操作指引。'''

from typing import TYPE_CHECKING, Annotated, Any

from agent_org.harness.capabilities.tools.contracts import worker_tool

if TYPE_CHECKING:
    from agent_org.harness.runtime import WorkerRuntime
else:
    # 独立工具目录也会读取本模块的声明，无需加载 Worker 实现。
    WorkerRuntime = Any


# 模型调用示例：skill(name="quote") 返回报价流程正文。
@worker_tool
def skill(
    name: Annotated[str, {
        "description": "当前可用技能目录中的准确名称。",
        "pattern": r"\S",
    }],
    *,
    state: WorkerRuntime,
) -> str:
    '''加载技能的完整操作指引。任务明确点名或明显匹配当前会话目录中的技能时，先调用此工具，再执行任务。'''
    return state.read_skill(name, include_location=True)


# 用途扩展根据此标记保留技能加载工具的单参数接口。
skill.loads_skills = True
