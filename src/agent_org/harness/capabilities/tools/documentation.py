'''渲染插件或 Skill 自有说明及示例，不维护具体工具的内容。

示例：render_documentation(text, schemas, strict=True) 将 tool-example 块转换为本轮参数示例。
'''
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
import json
from pathlib import Path
import re
from typing import TypeVar, cast

from jsonschema import Draft7Validator

from .strict_codec import _compile, decode_arguments, encode_arguments


PROMPT_MARKER = '\n\n<!-- enabled-tool-context -->\n'
# 同一批工具调用和它的并行线程沿用发起请求时的示例格式，宿主直接调用默认使用普通格式。
strict_tool_examples: ContextVar[bool] = ContextVar('strict_tool_examples', default=False)
EXAMPLE_PATTERN = re.compile(r'```tool-example\s*\n(.*?)\n```', re.DOTALL)
F = TypeVar('F', bound=Callable)


def with_instructions(function: F, path: Path) -> F:
    '''为本模块提供的函数绑定自有说明；示例：with_instructions(read, Path(__file__).with_name('read.md'))。'''
    @wraps(function)
    def documented(*args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)

    documented.tool_instructions = path.read_text(encoding='utf-8')
    return cast(F, documented)


def render_documentation(
    content: str, schemas: Mapping[str, dict], *, strict: bool = False,
) -> str:
    '''校验示例并按本轮格式渲染；示例：render_documentation(skill.content, schemas)。

    文档内的 tool-example JSON 包含 tool、intent、arguments；业务示例只维护这一份。
    字段拼错、工具未发布或必填参数缺失均拒绝发布，不静默跳过错误示例。
    '''
    def render(match: re.Match[str]) -> str:
        example = json.loads(match.group(1))
        if (not isinstance(example, dict) or set(example) != {'tool', 'intent', 'arguments'}
                or not isinstance(example['tool'], str) or not isinstance(example['intent'], str)
                or not isinstance(example['arguments'], dict)):
            raise ValueError('INVALID_TOOL_EXAMPLE')
        name = example['tool']
        if name not in schemas:
            raise ValueError('TOOL_DOCUMENTATION_DEPENDENCY_MISSING: ' + name)
        schema = schemas[name]
        values = deepcopy(example['arguments'])
        if 'purpose' not in schema.get('properties', {}):
            values.pop('purpose', None)
        active = next((branch for branch in schema.get('anyOf', [])
                       if values.get('operation') in branch.get('properties', {}).get('operation', {}).get('enum', [])), schema)
        for field in active.get('required', []):
            samples = active.get('properties', {}).get(field, {}).get('examples', [])
            if field not in values and samples:
                values[field] = deepcopy(samples[0])
        if not Draft7Validator(schema).is_valid(values):
            raise ValueError('INVALID_TOOL_EXAMPLE: ' + name)
        if strict:
            values = encode_arguments(values, schema)
            wire = _compile({**schema, 'additionalProperties': False}, schema)
            if (not Draft7Validator(wire).is_valid(values)
                    or not Draft7Validator(schema).is_valid(decode_arguments(values, schema))):
                raise ValueError('INVALID_STRICT_TOOL_EXAMPLE: ' + name)
        return (f"示例：{example['intent']}（{name}）\n```json\n"
                + json.dumps(values, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n```')

    rendered = EXAMPLE_PATTERN.sub(render, content)
    if '```tool-example' in rendered:
        raise ValueError('INVALID_TOOL_EXAMPLE_BLOCK')
    return rendered
