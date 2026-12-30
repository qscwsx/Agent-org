"""Session-local tool extensions. Business functions never receive extension fields.

Extensions decorate the same callable contract used by model presentation and
local validation. Dispatch is composed in registration order, without mutating
the original functions or sharing per-call metadata between worker threads.
"""
from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps
import inspect
from typing import Any, Callable
from weakref import WeakValueDictionary

from ...context.messages import ToolCall
from .schema import input_hints


@dataclass
class CallContext:
    call_id: str
    tool_name: str
    metadata: dict = field(default_factory=dict)
    arguments: dict = field(default_factory=dict)


def without_extension(function, identifier):
    remaining = {key: value for key, value in getattr(function, 'tool_input_extensions', {}).items()
                 if key != identifier}
    original = getattr(function, 'tool_business_function', function)
    if not remaining:
        return original

    @wraps(function)
    def forwarded(*args, **kwargs):
        raise RuntimeError('TOOL_EXTENSION_DISPATCH_REQUIRED')

    forwarded.tool_input_extensions = remaining
    forwarded.tool_business_function = original
    return forwarded


class InputExtension:
    """Add one model-provided field and consume it before business dispatch.

Selectors operate on trusted function metadata, not tool names. For operation
tools, operations selects which operation branches expose the field. The
optional around callback receives isolated metadata and a zero-argument next
call; it can validate business state, record results, or reject before execution.
"""
    def __init__(self, *, id: str, field: str, schema: dict, required=True,
                 annotation: Any = Any, applies_to: Callable = lambda function: True,
                 operations: Callable | None = None, around: Callable | None = None,
                 description='', error_code='INVALID_TOOL_ARGUMENTS'):
        self.id, self.field, self.schema = id, field, deepcopy(schema)
        self.required, self.annotation = required, annotation
        self.applies_to, self.operations, self.around = applies_to, operations, around
        self.description, self.error_code = description, error_code
        # 在途快照持有包装函数；目录更新后允许旧函数及其远端连接被回收。
        self._cache = WeakValueDictionary()

    def tools(self, functions):
        return [self.decorate(function) if self.applies_to(function) else function
                for function in functions]

    def decorate(self, function):
        installed = getattr(function, 'tool_input_extensions', {})
        if self.id in installed:
            return function
        key = id(function)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        signature = inspect.signature(function)
        from .operation_contracts import operation_schemas
        contracts = operation_schemas(function) or {}
        if (self.field in signature.parameters or any(
                self.field in branch.get('properties', {}) for branch in contracts.values())):
            raise ValueError('TOOL_EXTENSION_FIELD_COLLISION')
        hints = input_hints(function, signature)
        parameters = [p.replace(annotation=hints.get(p.name, p.annotation))
                      for p in signature.parameters.values()]
        selected = frozenset(self.operations(function)) if self.operations else None
        parameter = inspect.Parameter(self.field, inspect.Parameter.KEYWORD_ONLY,
            annotation=self.annotation,
            default=inspect.Parameter.empty if self.required and selected is None else None)
        position = next((i for i, p in enumerate(parameters)
                         if p.kind == inspect.Parameter.VAR_KEYWORD), len(parameters))
        parameters.insert(position, parameter)

        @wraps(function)
        def decorated(*args, **kwargs):
            raise RuntimeError('TOOL_EXTENSION_DISPATCH_REQUIRED')

        decorated.__signature__ = signature.replace(parameters=parameters)
        decorated.__annotations__ = {**hints, self.field: self.annotation}
        decorated.__doc__ = (inspect.getdoc(function) or '') + '\n' + self.description
        decorated.tool_input_extensions = {**installed, self.id: {
            'field': self.field, 'schema': deepcopy(self.schema), 'required': self.required,
            'operations': selected, 'error_code': self.error_code,
        }}
        decorated.tool_extension_originals = {
            **getattr(function, 'tool_extension_originals', {}), self.id: function}
        decorated.tool_business_function = getattr(function, 'tool_business_function', function)
        self._cache[key] = decorated
        return decorated

    def extract(
        self, call: ToolCall, functions: dict[str, Callable],
    ) -> tuple[ToolCall, dict[str, Callable], CallContext | None]:
        '''从 call 提取已校验的扩展字段并还原 functions 中的目标，不接收执行回调。

        例如 current, entries, metadata = extension.extract(call, functions)。
        未命中时 metadata 为 None，保留原调用。
        '''
        function = functions.get(call.name)
        if self.id not in getattr(function, 'tool_input_extensions', {}):
            return call, functions, None
        arguments = deepcopy(call.arguments)
        present = self.field in arguments
        value = arguments.pop(self.field, None)
        target = without_extension(function, self.id)
        metadata = {self.id: {self.field: value}} if present else {}
        context = CallContext(call.id, call.name, metadata, deepcopy(arguments))
        return ToolCall(call.id, call.name, arguments), {**functions, call.name: target}, context
