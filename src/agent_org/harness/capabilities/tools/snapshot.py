"""从同一组定义固定工具发布和校验字段，不持有调用运行时。"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field

from ...context.messages import ToolCall
from .contracts import ToolSpec
from .schema import validation_schema
from .validation import RUNTIME_FIELDS, validate_call


@dataclass(frozen=True)
class ToolSnapshot:
    """保存 owner 标识和 specs 定义。例如 adapter.snapshot().schemas() 返回校验字段。"""

    owner: object
    specs: tuple[ToolSpec, ...]
    _wire: tuple[dict, ...] = field(init=False, repr=False, compare=False)
    _validation: dict[str, dict] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """在签发步骤冻结发布与校验字段；调用者和模型协议只使用副本。"""
        wire = tuple(spec.model_schema() for spec in self.specs)
        schemas = {
            spec.name: validation_schema(spec.function, item['function']['parameters'])
            for spec, item in zip(self.specs, wire)
        }
        object.__setattr__(self, '_wire', wire)
        object.__setattr__(self, '_validation', schemas)
        # 依赖与内部字段始终在签发前检查。直接调用方可以完全跳过提示词渲染。
        for spec in self.specs:
            missing = set(spec.requires_tools) - schemas.keys()
            if missing:
                raise ValueError(
                    'TOOL_DEPENDENCY_MISSING: ' + spec.name + ': ' + ', '.join(sorted(missing))
                )
            if RUNTIME_FIELDS.intersection(schemas[spec.name].get('properties', {})):
                raise ValueError('TOOL_RUNTIME_FIELD_COLLISION: ' + spec.name)

    def validate(self, call: ToolCall) -> dict | None:
        """按快照查找工具并复用其校验入口。例如 snapshot.validate(call) 成功返回 None。"""
        if not isinstance(call.name, str):
            return {
                'success': False,
                'error': {'code': 'INVALID_ARGUMENT', 'message': '工具名须为字符串。', 'issues': []},
            }
        for spec in self.specs:
            if spec.name == call.name:
                return spec.validate(call, self._validation[spec.name])
        return validate_call(call, require_purpose=False, reserved=RUNTIME_FIELDS)

    @property
    def functions(self) -> list[Callable]:
        """返回该步可调用函数。示例：模拟模型可通过 snapshot.functions 获取调用名。"""
        return [spec.function for spec in self.specs]

    def schemas(self) -> dict[str, dict]:
        """取本地校验副本。例如 snapshot.schemas()['skill']。"""
        return deepcopy(self._validation)

    def model_tools(self) -> list[dict]:
        """取实际发布的 API 工具定义。例如 model.bind_tools(snapshot.model_tools())。"""
        return deepcopy(list(self._wire))
