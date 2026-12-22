"""公开本地工具声明、工具定义和插件接口。"""
from .contracts import SkillSpec, ToolInfo, ToolSpec
from .decorators import tool
from .plugins import ToolContribution, ToolPluginContext, ToolPluginManifest, ToolPluginRegistration

__all__ = ['tool', 'SkillSpec', 'ToolInfo', 'ToolSpec', 'ToolContribution', 'ToolPluginContext',
           'ToolPluginManifest', 'ToolPluginRegistration']
