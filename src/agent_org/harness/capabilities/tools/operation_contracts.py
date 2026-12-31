"""读取工具自己声明的操作分支，并在调用前重组已校验的参数。"""
from collections.abc import Callable, Mapping


def operation_schemas(function: Callable) -> Mapping[str, dict[str, object]] | None:
    """返回 function 显式声明的操作分支。例如 operation_schemas(echo) 默认返回 None。"""
    return getattr(function, 'tool_operation_schemas', None)


def internal_arguments(parameters: Mapping[str, object]) -> dict[str, object]:
    """按操作入口的约定重组 parameters，禁止再嵌套一层 arguments。

    例如 internal_arguments({'operation': 'show', 'text': '甲'}) 将 text 放入 arguments。
    """
    if 'arguments' in parameters:
        raise ValueError('NESTED_TOOL_ARGUMENTS_NOT_ALLOWED')
    return {'operation': parameters.get('operation'),
            'arguments': {key: value for key, value in parameters.items() if key != 'operation'}}
