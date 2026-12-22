'''由函数签名和插件的 Annotated 约束生成模型及本地校验共用的工具定义。'''
from copy import deepcopy
from functools import wraps
import inspect
import json
import types
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Literal, Union, get_args, get_origin, get_type_hints

from .operation_contracts import operation_schemas
from .validation import ArgumentValidator


def input_hints(function: Callable, signature: inspect.Signature) -> dict[str, object]:
    """按原函数的命名空间逐项解析公开参数，跳过返回类型及隐藏参数。

    例如 input_hints(search, inspect.signature(search)) 保留 limit 的 Annotated
    约束。无法解析的输入注解在装配时报告函数名与参数名。
    """
    namespace = inspect.unwrap(function).__globals__
    hints: dict[str, object] = {}
    for name, parameter in signature.parameters.items():
        if parameter.annotation is inspect.Parameter.empty:
            continue
        annotations = types.SimpleNamespace(__annotations__={name: parameter.annotation})
        try:
            hints[name] = get_type_hints(
                annotations, globalns=namespace, include_extras=True,
            )[name]
        except (NameError, TypeError, SyntaxError, AttributeError) as error:
            raise ValueError(
                f'INVALID_TOOL_ANNOTATION: {function.__name__}.{name} 的输入注解无法解析'
            ) from error
    return hints


def freeze_input(function: Callable) -> Callable:
    """为本次注册固定业务字段。例如 freeze_input(read_file) 保留当前宿主的读取上限。

    不修改原函数。显式远端定义和兼容操作分支继续由各自的契约提供字段。
    """
    if getattr(function, 'mcp_input_schema', None) is not None:
        return function
    parameters = function_to_tool(function)['function']['parameters']
    if operation_schemas(function):
        return function

    @wraps(function)
    def registered(*args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)

    registered._registered_input = parameters
    return registered


def annotation_schema(annotation):
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        # 插件在类型旁拥有范围与说明；例如 Annotated[int, {'minimum': 0}]。
        schema = annotation_schema(args[0])
        for metadata in args[1:]:
            if isinstance(metadata, dict):
                schema.update(deepcopy(metadata))
        return schema
    if annotation in (Any, inspect.Parameter.empty):
        return {}
    if origin in (Union, types.UnionType):
        return {'anyOf': [annotation_schema(arg) for arg in args]}
    if origin is Literal:
        return {'enum': list(args)}
    if origin is tuple and args and args[-1] is not Ellipsis:
        return {'type': 'array', 'items': [annotation_schema(arg) for arg in args],
                'minItems': len(args), 'maxItems': len(args)}
    if origin in (list, set, tuple, frozenset, Sequence) or annotation in (list, tuple, set):
        return {'type': 'array', 'items': annotation_schema(args[0]) if args else {}}
    if origin in (dict, Mapping) or annotation is dict:
        return {'type': 'object', 'additionalProperties': annotation_schema(args[1]) if len(args) == 2 else True}
    return {'type': {str: 'string', int: 'integer', float: 'number', bool: 'boolean',
                     type(None): 'null'}.get(annotation, 'string')}


def function_to_tool(function: Callable[..., object]) -> dict[str, object]:
    '''发布本地或代理函数的定义。示例：function_to_tool(read)["function"]["parameters"]。'''
    # 远端代理的 Python 签名仅负责转发，模型和本地校验共用服务端发布的字段约束。
    explicit = getattr(function, 'mcp_input_schema', None)
    if explicit is not None:
        parameters = deepcopy(explicit)
        for item in getattr(function, 'tool_input_extensions', {}).values():
            field = item['field']
            if field in parameters.get('properties', {}):
                raise ValueError('TOOL_EXTENSION_FIELD_COLLISION: ' + field)
            parameters.setdefault('properties', {})[field] = deepcopy(item['schema'])
            if item['required']:
                parameters.setdefault('required', []).append(field)
        return {'type': 'function', 'function': {
            'name': function.__name__, 'description': inspect.getdoc(function) or '',
            'parameters': parameters,
        }}
    original = getattr(function, 'tool_business_function', function)
    base = getattr(original, '_registered_input', None)
    if base is not None:
        # 每次发布只扩展副本，原始定义不随其他宿主的注册、配置或扩展开关变化。
        parameters = deepcopy(base)
        for extension in getattr(function, 'tool_input_extensions', {}).values():
            field = extension['field']
            parameters['properties'][field] = deepcopy(extension['schema'])
            if extension['required'] and field not in parameters['required']:
                parameters['required'].append(field)
        return {'type': 'function', 'function': {
            'name': function.__name__, 'description': inspect.getdoc(function) or '',
            'parameters': parameters,
        }}
    signature = inspect.signature(function)
    hints = input_hints(function, signature)
    properties, required = {}, []
    extra = False
    extensions = getattr(function, 'tool_input_extensions', {})
    injected = {item['field'] for item in extensions.values()}
    for name, parameter in signature.parameters.items():
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            extra = True
            continue
        if parameter.kind == inspect.Parameter.VAR_POSITIONAL:
            continue
        annotation = hints.get(name, parameter.annotation)
        properties[name] = annotation_schema(annotation)
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
        elif name not in injected:
            # 签名决定默认值。进程内标记和非有限数字不能作为模型参数发送。
            try:
                encoded = json.dumps(parameter.default, allow_nan=False)
            except (TypeError, ValueError, RecursionError):
                properties[name].pop('default', None)
            else:
                default = json.loads(encoded)
                # 省略参数时 Python 直接采用默认值，按与显式传参相同的规则预先校验。
                error = next(ArgumentValidator(properties[name]).iter_errors(default), None)
                if error is not None:
                    raise ValueError(
                        f'INVALID_TOOL_DEFAULT: {function.__name__}.{name} '
                        f'默认值不满足约束 {error.validator}'
                    )
                properties[name]['default'] = default
    for extension in extensions.values():
        properties[extension['field']] = deepcopy(extension['schema'])
    operations = operation_schemas(function)
    branches = None
    if operations:
        properties.pop('arguments', None)
        required = [name for name in required if name != 'arguments']
        properties['operation'] = {'type': 'string', 'enum': list(operations),
                                   'description': '操作名；所有业务参数与 operation 同级，不再嵌套 arguments。'}
        shared = deepcopy(properties)
        branches = []
        for operation, fields in operations.items():
            branch = deepcopy(fields)
            branch['properties'] = {**deepcopy(shared), **branch.get('properties', {})}
            branch['properties']['operation'] = {'type': 'string', 'enum': [operation]}
            branch['required'] = list(dict.fromkeys([*required, *branch.get('required', [])]))
            branch['additionalProperties'] = False
            for extension in extensions.values():
                selected = extension['operations']
                name = extension['field']
                if selected is not None:
                    if operation in selected:
                        if extension['required']:
                            branch['required'].append(name)
                    else:
                        branch['properties'].pop(name, None)
                        branch['required'] = [key for key in branch['required'] if key != name]
            branches.append(branch)
            for name, definition in fields.get('properties', {}).items():
                previous = properties.get(name)
                if previous is not None and previous != definition:
                    alternatives = previous.get('anyOf', [previous])
                    if definition not in alternatives:
                        properties[name] = {'anyOf': [*alternatives, deepcopy(definition)]}
                else:
                    properties[name] = deepcopy(definition)
        extra = False
    parameters = {'type': 'object', 'properties': properties, 'required': required,
                  'additionalProperties': extra}
    if branches:
        parameters['anyOf'] = branches
    tool = {'type': 'function', 'function': {
        'name': function.__name__, 'description': inspect.getdoc(function) or '',
        'parameters': parameters,
    }}
    return tool


def validation_schema(
    function: Callable, parameters: dict[str, object] | None = None,
) -> dict[str, object]:
    """从同一份发布字段生成本地校验视图。例如 validation_schema(echo, public_parameters)。"""
    schema = (deepcopy(parameters) if parameters is not None
              else function_to_tool(function)['function']['parameters'])
    branches = schema.pop('anyOf', None) if operation_schemas(function) else None
    if branches:
        schema['allOf'] = [
            {'if': {'properties': {'operation': branch['properties']['operation']}, 'required': ['operation']},
             'then': branch} for branch in branches
        ]
    schema['x-input-extensions'] = deepcopy(getattr(function, 'tool_input_extensions', {}))
    return schema


from .execution_contract import WSL_OPERATION_SCHEMAS
