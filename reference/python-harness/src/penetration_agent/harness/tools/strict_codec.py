"""Provider-neutral strict JSON schema encoding and decoding."""
from copy import deepcopy
import json
import math
from jsonschema import Draft7Validator

def _resolve(schema, root):
    seen = set()
    while '$ref' in schema:
        ref = schema['$ref']
        if not ref.startswith('#/') or ref in seen:
            raise ValueError('Unsupported recursive or external strict tool schema reference')
        seen.add(ref)
        value = root
        for part in ref[2:].split('/'):
            value = value[part.replace('~1', '/').replace('~0', '~')]
        schema = {**value, **{k: v for k, v in schema.items() if k != '$ref'}}
    return schema


def _json_encoding(schema):
    if schema.get('type') == 'object' and schema.get('additionalProperties', True) is not False:
        return 'object'
    if not any(key in schema for key in ('type', 'anyOf', 'enum', 'const')):
        return 'value'
    return None


def _nullable(schema):
    return Draft7Validator(schema).is_valid(None)


def _compile(schema, root):
    schema = _resolve(schema, root)
    encoding = _json_encoding(schema)
    if encoding:
        return {'type': 'string', 'description': (schema.get('description', '') +
                f' Strict transport: encode this JSON {encoding} as a JSON string. '
                'The host decodes it before validating the original business schema.').strip()}
    result = {key: deepcopy(schema[key]) for key in (
        'type', 'description', 'enum', 'pattern', 'minimum', 'maximum',
        'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf',
    ) if key in schema}
    if 'const' in schema:
        result['enum'] = [schema['const']]
    if isinstance(result.get('type'), list):
        kinds = result.pop('type')
        return {'anyOf': [_compile({**schema, 'type': kind}, root) for kind in kinds]}
    if schema.get('type') == 'object':
        properties = {}
        required = schema.get('required', [])
        for name, child in schema.get('properties', {}).items():
            compiled = _compile(child, root)
            if name not in required and not _nullable(compiled):
                compiled = {'anyOf': [*compiled.get('anyOf', [compiled]), {'type': 'null'}],
                            'description': (compiled.get('description', '') +
                                            ' Optional business field. Use null when unused; do not invent a value.').strip()}
            branches = schema.get('anyOf', [])
            selected = [branch for branch in branches if name in branch.get('properties', {})]
            if selected and all('operation' in branch.get('properties', {}) for branch in selected):
                applicable = [op for branch in selected for op in branch['properties']['operation'].get('enum', [])]
                mandatory = [op for branch in selected if name in branch.get('required', [])
                             for op in branch['properties']['operation'].get('enum', [])]
                usage = ' Applies only when operation is ' + ', '.join(applicable) + '.'
                if len(selected) < len(branches):
                    usage += ' For EVERY other operation, this field MUST be null, never zero or an empty string.'
                if mandatory:
                    usage += ' Required and non-null for operation: ' + ', '.join(mandatory) + '.'
                compiled['description'] = compiled.get('description', '') + usage
            properties[name] = compiled
        result.update(properties=properties, required=list(properties), additionalProperties=False)
        # A live root-only anyOf probe returned {}. Keep explicit root fields;
        # operation-specific constraints stay local.
    elif 'anyOf' in schema:
        alternatives = [_compile(branch, root) for branch in schema['anyOf']]
        result['anyOf'] = [child for branch in alternatives for child in branch.get('anyOf', [branch])]
    if schema.get('type') == 'array':
        items = schema.get('items', {})
        result['items'] = ({'anyOf': [_compile(item, root) for item in items]}
                           if isinstance(items, list) else _compile(items, root))
    if schema.get('format') in {'email', 'hostname', 'ipv4', 'ipv6', 'uuid'}:
        result['format'] = schema['format']
    return result


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('Non-finite JSON number')
    return number


def _reject_constant(value):
    raise ValueError('Non-standard JSON constant')


def _decode(value, schema, root):
    schema = _resolve(schema, root)
    encoding = _json_encoding(schema)
    if encoding and isinstance(value, str):
        try:
            decoded = json.loads(value, parse_constant=_reject_constant, parse_float=_finite_float)
        except (ValueError, RecursionError):
            return value  # Native validation rejects invalid JSON-object strings.
        return decoded if encoding == 'value' or isinstance(decoded, dict) else value
    if schema.get('type') == 'object' and isinstance(value, dict):
        properties, required = schema.get('properties', {}), schema.get('required', [])
        active = next((branch for branch in schema.get('anyOf', [])
                       if value.get('operation') in branch.get('properties', {}).get('operation', {}).get('enum', [])), None)
        active_properties = active.get('properties', {}) if active else properties
        required = active.get('required', required) if active else required
        result = {}
        for name, item in value.items():
            child = properties.get(name)
            if child is None:
                result[name] = item  # Never erase an unexpected field to pass validation.
            elif item is None and name not in active_properties:
                continue  # Strict root schemas include padding for other operations.
            elif item is None and name not in required and not _nullable(_resolve(child, root)):
                continue
            else:
                result[name] = _decode(item, active_properties.get(name, child), root)
        return result
    if schema.get('type') == 'array' and isinstance(value, list):
        items = schema.get('items', {})
        if isinstance(items, list) and not items:
            return value
        return [_decode(item, items[min(index, len(items)-1)] if isinstance(items, list) else items, root)
                for index, item in enumerate(value)]
    if 'anyOf' in schema:
        for branch in schema['anyOf']:
            if Draft7Validator(_compile(branch, root)).is_valid(value):
                return _decode(value, branch, root)
    return value


def decode_arguments(arguments, schema):
    if not isinstance(arguments, dict):
        return arguments
    return _decode(arguments, {**schema, 'additionalProperties': False}, schema)


def _encode(value, schema, root):
    schema = _resolve(schema, root)
    if _json_encoding(schema):
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    if schema.get('type') == 'object' and isinstance(value, dict):
        return {name: _encode(value[name], child, root) if name in value else None
                for name, child in schema.get('properties', {}).items()}
    if schema.get('type') == 'array' and isinstance(value, list):
        items = schema.get('items', {})
        return [_encode(item, items[min(index, len(items)-1)] if isinstance(items, list) else items, root)
                for index, item in enumerate(value)]
    for branch in schema.get('anyOf', []):
        if Draft7Validator(_resolve(branch, root)).is_valid(value):
            return _encode(value, branch, root)
    return deepcopy(value)


def encode_arguments(arguments, schema):
    """Build demonstrative strict arguments from validated native examples only."""
    return _encode(arguments, {**schema, 'additionalProperties': False}, schema)


