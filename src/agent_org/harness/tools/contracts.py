'''保存插件拥有的工具实现、说明和依赖，以及按需加载的 Skill 整体定义。'''
from __future__ import annotations
from dataclasses import dataclass, replace
import inspect
import re
from typing import Callable

from ..plugin_metadata import validate_plugin_metadata
from .schema import function_to_tool, validation_schema


@dataclass(frozen=True)
class ToolInfo:
    '''工具所属模块提供的设置目录项；示例：ToolInfo('echo', '回显', '返回输入文字。')。'''

    id: str
    name: str
    description: str
    requires_tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        '''校验函数身份与展示文案；示例：不接受空名称或重复使用插件 ID。'''
        if not isinstance(self.id, str) or not re.fullmatch(r'[a-zA-Z_][a-zA-Z0-9_]{0,95}', self.id):
            raise ValueError('INVALID_TOOL_NAME')
        validate_plugin_metadata(self.id, self.name, self.description)


@dataclass(frozen=True)
class ToolSpec:
    '''将实现、说明和工具依赖归属到稳定身份，保留原函数的 Schema 与调度元数据。

    示例：ToolSpec('example.echo', echo, instructions=prompt)；通过注册与撤销替换定义。
    '''
    id: str
    function: Callable
    instructions: str = ''
    requires_tools: tuple[str, ...] = ()
    # 宿主导入的工具只能供该会话使用；包装函数和快照转换均保留此授权范围。
    outbound_only: bool = False

    def __post_init__(self) -> None:
        '''校验发布元数据；示例：ToolSpec('example.echo', echo)。'''
        if not self.id or not isinstance(self.id, str):
            raise ValueError('INVALID_TOOL_ID')
        if not inspect.isfunction(self.function) or inspect.iscoroutinefunction(self.function):
            raise TypeError('Tool entry must be a synchronous Python function')
        if (not isinstance(self.instructions, str) or not isinstance(self.requires_tools, tuple)
                or any(not isinstance(name, str) or not name for name in self.requires_tools)):
            raise ValueError('INVALID_TOOL_DOCUMENTATION')

    @classmethod
    def from_function(cls, function: Callable, *, plugin_id: str = 'host') -> ToolSpec:
        '''读取实现所属的说明属性；示例：ToolSpec.from_function(echo, plugin_id='example')。'''
        return cls(plugin_id + '.' + function.__name__, function,
                   getattr(function, 'tool_instructions', ''),
                   tuple(getattr(function, 'requires_tools', ())))

    @property
    def name(self):
        return self.function.__name__

    def model_schema(self):
        return function_to_tool(self.function)

    def validation_schema(self):
        return validation_schema(self.function)

    def with_function(self, function):
        if function.__name__ != self.name:
            raise ValueError('Tool transforms must preserve names')
        return replace(self, function=function)


def tool_spec(value, *, plugin_id='host'):
    return value if isinstance(value, ToolSpec) else ToolSpec.from_function(value, plugin_id=plugin_id)


@dataclass(frozen=True)
class SkillSpec:
    """Installed-plugin instructions and tools activated only after a Skill read."""
    id: str
    description: str
    content: str
    tools: tuple[ToolSpec | Callable, ...] = ()

    def __post_init__(self):
        if (not isinstance(self.id, str) or not self.id.strip() or self.id.strip().casefold() == 'list all'
                or not isinstance(self.description, str) or not self.description.strip()
                or not isinstance(self.content, str) or not self.content.strip()):
            raise ValueError('INVALID_PLUGIN_SKILL')
