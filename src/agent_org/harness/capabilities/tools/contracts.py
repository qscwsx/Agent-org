'''保存插件拥有的工具实现、说明和依赖，以及按需加载的 Skill 整体定义。'''
from __future__ import annotations
from dataclasses import dataclass, replace
import inspect
from functools import wraps
import re
from typing import Callable

from ...context.messages import ToolCall
from ...plugin_metadata import validate_plugin_metadata
from .decorators import prepare_tool, validate_tool_entry
from .validation import RUNTIME_FIELDS, validate_call
from .operation_contracts import internal_arguments, operation_schemas
from .schema import freeze_input, function_to_tool, validation_schema


def invoke_tool(
    function: Callable,
    arguments: dict[str, object],
    auth: str | None,
    *,
    context: object | None = None,
) -> object:
    """按已发布的 function 调用约定传递校验后的 arguments 和单项 auth。

    context 是可信调用方提供的运行环境，默认无。只向显式包装的工具提供内部参数。
    例如 invoke_tool(echo, {'value': '甲'}, None) 向 echo 传入 value 并返回甲。
    """
    if operation_schemas(function):
        # 显式声明操作分支的工具将业务参数归入内层，包装器声明的参数仍在外层。
        wrapped = internal_arguments(arguments)
        payload = wrapped['arguments']
        for name in inspect.signature(function).parameters:
            if name not in {'operation', 'arguments'} and name in payload:
                wrapped[name] = payload.pop(name)
        arguments = wrapped
    runtime = getattr(function, 'runtime_invoke', None)
    if runtime is None:
        return function(**arguments)
    return runtime(context, auth, arguments)


def runtime_tool(
    function: Callable, fields: tuple[str, ...], supply: Callable,
) -> Callable:
    """发布业务签名，在最终执行时由可信运行时补齐内部参数。

    示例：runtime_tool(lookup, ('auth',), supply) 从公开参数中隐藏凭证。
    """
    # 在包装函数隐藏原始入口类型之前检查实际接收参数的函数。
    validate_tool_entry(function)
    signature = inspect.signature(function)
    public = [p for name, p in signature.parameters.items() if name not in fields]

    @wraps(function)
    def published(**arguments: object) -> object:
        """模型可见的入口只能经已准入派发调用。"""
        raise RuntimeError('TOOL_RUNTIME_REQUIRED')

    published.__signature__ = signature.replace(parameters=public)
    published.accepts_auth = 'auth' in fields
    published.runtime_invoke = lambda context, auth, args: function(
        **args, **supply(context, auth),
    )
    return published


def transform_tool(function: Callable, transform: Callable[[Callable], Callable]) -> Callable:
    """保留宿主包装的调用顺序，包括需要逐调用注入的工具。例如 transform_tool(skill, audit)。"""
    published = transform(function)
    runtime = getattr(function, 'runtime_invoke', None)
    if published is function:
        return published
    # 纯请求工具没有 runtime_invoke，包装后仍须由调用方按原登记处理请求。
    if hasattr(function, 'remote_ticket'):
        published.remote_ticket = function.remote_ticket
    if getattr(function, 'loads_skills', False):
        published.loads_skills = True
    if runtime is None:
        return published

    def invoke(context: object, auth: str | None, arguments: dict[str, object]) -> object:
        """受保护工具仅向包装器交付无凭证的业务签名，包装器可以拒绝或继续执行。"""
        @wraps(function)
        def admitted(**fields: object) -> object:
            return runtime(context, auth, fields)
        return transform(admitted)(**arguments)

    published.runtime_invoke = invoke
    for name in (
        'accepts_auth', 'requires_sandbox', 'uses_binding_reader', 'scheduling_barrier',
        'redact_arguments', 'builtin_sandbox',
    ):
        if getattr(function, name, False):
            setattr(published, name, True)
    return published


def credential_tool(function: Callable) -> Callable:
    """为可信工具隐藏内部关键字参数 auth，缺省时仍把 None 交给工具。

    例如用 @credential_tool 装饰 lookup(key: str, *, auth: str | None)，
    调用方在业务参数之外传入 auth，模型只看到 key。
    """
    return runtime_tool(function, ('auth',), lambda context, auth: {'auth': auth})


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
        validate_tool_entry(self.function)
        # 每个定义分别装配，保留原函数供其他 Host 使用。换装扩展时不重复包装。
        object.__setattr__(self, 'function', prepare_tool(self.function))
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

    def validate(self, call: ToolCall, schema: dict) -> dict | None:
        """依据发布时的字段检查一次业务参数。成功返回 None，失败返回结构化反馈。"""
        return validate_call(
            call, schema, reserved=RUNTIME_FIELDS,
            require_purpose='presentation.purpose' in schema.get('x-input-extensions', {}),
        )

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


@dataclass(frozen=True)
class SkillRequest:
    '''按完整名称请求一份技能正文。例如 SkillRequest('office/quote') 不携带会话对象。'''

    name: str


def prepare_definitions(
    definitions: tuple[ToolSpec, ...],
) -> tuple[tuple[ToolSpec, ToolSpec], ...]:
    '''核对一批 definitions 的名称和 ID，返回原定义与固定输入约束的发布定义。

    例如 prepare_definitions((spec,)) 产生一对定义。重名或 ID 冲突时拒绝整批。
    '''
    pending: dict[str, ToolSpec] = {}
    ids: set[str] = set()
    for spec in definitions:
        if spec.name in pending:
            if pending[spec.name] == spec:
                continue
            raise ValueError('Duplicate tool name: ' + spec.name)
        if spec.id in ids:
            raise ValueError('Duplicate tool ID: ' + spec.id)
        pending[spec.name] = spec
        ids.add(spec.id)
    return tuple(
        (spec, spec.with_function(freeze_input(spec.function))) for spec in pending.values()
    )


def check_tool_fields(functions: list[Callable]) -> None:
    '''校验函数的公开字段。调用 check_tool_fields([echo])，保留字段冲突时拒绝登记。'''
    for function in functions:
        fields = function_to_tool(function)['function']['parameters']['properties']
        if RUNTIME_FIELDS.intersection(fields):
            raise ValueError('TOOL_RUNTIME_FIELD_COLLISION: ' + function.__name__)
