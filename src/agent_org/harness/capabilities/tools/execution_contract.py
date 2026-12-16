'''兼容旧多操作执行入口，并提供与工具名称无关的可信执行语义。'''
from collections.abc import Callable, Mapping

def _object(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required),
            'additionalProperties': False}


# Ranges mirror the execution service; wrappers preserve this trusted metadata.
WSL_OPERATION_SCHEMAS = {
    'execute': _object({
        'command': {'type': 'string', 'minLength': 1, 'pattern': r'\S'},
        'yield_time_ms': {'type': 'integer', 'minimum': 0, 'maximum': 30000},
        'max_runtime_ms': {'type': 'integer', 'minimum': 1, 'maximum': 3600000},
    }, ['command']),
    'read': _object({
        'session_id': {'type': 'string', 'minLength': 1},
        'cursor': {'type': 'string'},
        'max_output_bytes': {'type': 'integer', 'minimum': 4, 'maximum': 65536},
        'wait_ms': {'type': 'integer', 'minimum': 0, 'maximum': 30000},
    }, ['session_id']),
    'terminate': _object({
        'session_id': {'type': 'string', 'minLength': 1},
        'grace_ms': {'type': 'integer', 'minimum': 0, 'maximum': 10000},
    }, ['session_id']),
    'list': _object({}),
}


def is_execution_tool(function):
    # The legacy name remains accepted for persisted conversations and adapters.
    return bool(getattr(function, 'execution_job', False) or getattr(function, '__name__', '') == 'wsl')


def execution_operation(function: Callable, arguments: Mapping[str, object]) -> str | None:
    '''取得注册定义的固定操作，兼容旧入口；示例：execution_operation(read, {})。'''
    if not is_execution_tool(function):
        return None
    operation = getattr(function, 'execution_operation', None) or arguments.get('operation')
    return operation if isinstance(operation, str) else None
