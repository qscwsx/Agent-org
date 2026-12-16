"""Flat model parameters; internal operation dispatch remains an implementation detail."""
import inspect


def contracts(name):
    # Common execution contracts remain available to explicitly named legacy tools.
    # Business plugins attach their own schemas during trusted registration.
    from .execution_contract import WSL_OPERATION_SCHEMAS
    return WSL_OPERATION_SCHEMAS if name == 'wsl' else None


def operation_schemas(function):
    explicit = getattr(function, 'tool_operation_schemas', None)
    if explicit:
        return explicit
    parameters = inspect.signature(function).parameters
    if 'operation' in parameters and 'arguments' in parameters:
        return contracts(function.__name__)
    return None


def internal_arguments(parameters):
    """Convert validated flat business fields for the existing internal dispatcher."""
    if 'arguments' in parameters:
        raise ValueError('NESTED_TOOL_ARGUMENTS_NOT_ALLOWED')
    return {'operation': parameters.get('operation'),
            'arguments': {key: value for key, value in parameters.items() if key != 'operation'}}
