"""Session-local tool extensions. Business functions never receive extension fields.

Extensions decorate the same callable contract used by model presentation and
local validation. Dispatch is composed in registration order, without mutating
the original functions or sharing per-call metadata between worker threads.
"""
from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps
import inspect
from threading import RLock
from typing import Any, Callable, get_type_hints
from weakref import WeakValueDictionary

from ...context.messages import ToolCall, ToolMessage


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


class ToolExtensions:
    def __init__(self):
        self._items = ()
        self._lock = RLock()
        self._frozen = False

    def freeze(self):
        """Fix extension ownership before publishing schemas to a model/client."""
        with self._lock:
            self._frozen = True

    def __contains__(self, identifier):
        return any(item.id == identifier for item in self._items)

    def add(self, extension):
        """Register an extension once; conflicting IDs fail before publication."""
        with self._lock:
            for item in self._items:
                if item is extension:
                    return self
                if item.id == extension.id:
                    raise ValueError('TOOL_EXTENSION_ID_COLLISION')
            if self._frozen:
                raise ValueError('TOOL_EXTENSIONS_ALREADY_PUBLISHED')
            self._items = (*self._items, extension)
        return self

    def tools(self, functions):
        result = list(functions)
        for extension in self._items:
            result = extension.tools(result)
        return result

    def dispatch(self, call, functions, execute, *, cancelled=False):
        items = self._items

        def invoke(index, current, registry):
            if index == len(items):
                return execute(current, registry)
            return items[index].dispatch(current, registry,
                lambda next_call, next_registry: invoke(index + 1, next_call, next_registry),
                cancelled=cancelled)

        return invoke(0, call, functions)

    def rejected(self, call, functions, result):
        """Let owners audit/refine a rejection without entering execution hooks."""
        for extension in self._items:
            callback = getattr(extension, 'on_rejected', None)
            if callback is not None:
                replacement = callback(call, functions, result)
                if replacement is not None:
                    if (not isinstance(replacement, ToolMessage) or replacement.tool_call_id != call.id
                            or not isinstance(replacement.content, dict) or replacement.content.get('success') is not False):
                        raise ValueError('TOOL_REJECTION_MUST_REMAIN_REJECTED')
                    result = replacement
        return result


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
        try:
            hints = get_type_hints(function, include_extras=True)
        except (NameError, TypeError):
            hints = {}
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

    def dispatch(self, call, functions, execute, *, cancelled=False):
        function = functions.get(call.name)
        definitions = getattr(function, 'tool_input_extensions', {})
        definition = definitions.get(self.id)
        if definition is None:
            return execute(call, functions)
        if not isinstance(call.arguments, dict):
            return ToolMessage(call.id, {'success': False, 'error': {'code': 'INVALID_TOOL_ARGUMENTS'}})
        arguments = deepcopy(call.arguments)
        from .validation import ArgumentValidator
        selected = definition['operations']
        applicable = selected is None or (isinstance(arguments.get('operation'), str) and arguments['operation'] in selected)
        present = self.field in arguments
        value = arguments.pop(self.field, None)
        invalid = (present and not applicable or applicable and (
            self.required and not present or present and not ArgumentValidator(self.schema).is_valid(value)))
        if invalid:
            return ToolMessage(call.id, {'success': False, 'error': {
                'code': self.error_code, 'message': '工具扩展参数无效，工具未执行。',
                'issues': [{'path': '$.' + self.field, 'rule': 'extension_field'}]}})
        target = without_extension(function, self.id)
        next_call = lambda: execute(ToolCall(call.id, call.name, arguments), {**functions, call.name: target})
        context = CallContext(call.id, call.name, {self.id: {self.field: value}} if present else {}, deepcopy(arguments))
        return self.around(context, next_call) if self.around else next_call()
