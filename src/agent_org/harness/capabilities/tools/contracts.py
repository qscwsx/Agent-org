'''保存插件拥有的工具实现、说明和依赖，以及按需加载的 Skill 整体定义。'''
from __future__ import annotations
from dataclasses import dataclass, replace
import inspect
from functools import wraps
import re
from typing import Callable

from ...plugin_metadata import validate_plugin_metadata
from .schema import function_to_tool, validation_schema


def runtime_tool(
    function: Callable, fields: tuple[str, ...], supply: Callable,
) -> Callable:
    """发布业务签名，在最终执行时由可信运行时补齐内部参数。

    示例：runtime_tool(skill, ('state',), worker_arguments) 发布仅含 name 的函数。
    """
    signature = inspect.signature(function)
    public = [p for name, p in signature.parameters.items() if name not in fields]

    @wraps(function)
    def published(**arguments: object) -> object:
        """模型可见的入口只能经已准入派发调用。"""
        raise RuntimeError('TOOL_RUNTIME_REQUIRED')

    published.__signature__ = signature.replace(parameters=public)
    published.runtime_invoke = lambda state, binding, args: function(
        **args, **supply(state, binding),
    )
    return published


def transform_tool(function: Callable, transform: Callable[[Callable], Callable]) -> Callable:
    """保留宿主包装的调用顺序，包括需要逐调用注入的工具。例如 transform_tool(skill, audit)。"""
    published = transform(function)
    runtime = getattr(function, 'runtime_invoke', None)
    if runtime is None or published is function:
        return published

    def invoke(state: object, binding: object, arguments: dict[str, object]) -> object:
        """受保护工具仅向包装器交付无凭证的业务签名，包装器可以拒绝或继续执行。"""
        @wraps(function)
        def admitted(**fields: object) -> object:
            return runtime(state, binding, fields)
        return transform(admitted)(**arguments)

    published.runtime_invoke = invoke
    for name in ('requires_sandbox', 'uses_binding_reader', 'scheduling_barrier', 'loads_skills'):
        if getattr(function, name, False):
            setattr(published, name, True)
    return published


def worker_tool(function: Callable) -> Callable:
    """仅向声明需要会话的内置工具注入状态。例如用 @worker_tool 修饰 skill。"""
    return runtime_tool(function, ('state',), lambda state, binding: {'state': state})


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

    示例：ToolSpec('example.echo', echo) 使用 echo 自身的工具和参数描述。
    '''
    id: str
    function: Callable
    # 调用说明优先写在工具和参数的 description 中，仅在系统提示词需要额外说明时填写此字段。
    instructions: str = ''
    requires_tools: tuple[str, ...] = ()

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
    '''可按 ID 读取的 Skill 定义。例如 SkillSpec('quote', '报价流程', '核对税率。')。'''
    id: str
    description: str
    content: str
    tools: tuple[ToolSpec | Callable, ...] = ()

    def __post_init__(self) -> None:
        '''构造时校验必填内容。例如 SkillSpec('', '报价', '核对税率') 会拒绝空 ID。'''
        if (
            not isinstance(self.id, str)
            or not self.id.strip()
            or not isinstance(self.description, str)
            or not self.description.strip()
            or not isinstance(self.content, str)
            or not self.content.strip()
        ):
            raise ValueError('INVALID_PLUGIN_SKILL')
