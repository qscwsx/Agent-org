'''提供当前会话的 Skill 目录和按需加载入口，由插件加载器绑定适配器。'''

from typing import Annotated

from agent_org.harness.tools.adapter import ToolAdapter


_adapter: ToolAdapter | None = None


def bind_tool_adapter(adapter: ToolAdapter) -> None:
    '''绑定本模块所属会话。示例：加载插件时调用 bind_tool_adapter(adapter)。'''
    global _adapter
    _adapter = adapter


def skill(
    query: Annotated[str, {"description": "填 list all 列目录，或填目录中的完整 Skill ID。"}],
) -> list[dict[str, str]] | str:
    '''列出当前会话可用的 Skill，或返回指定 Skill 的完整正文并启用其已授权工具。'''
    if _adapter is None:
        raise RuntimeError("Skill 工具尚未绑定会话")
    if " ".join(query.split()).casefold() == "list all":
        return _adapter.get_skill_descriptions()
    return _adapter.read_skill(query.strip())


# 适配器用此标记识别加载入口，并在插件停用时同步更新目录。
skill.loads_skills = True
