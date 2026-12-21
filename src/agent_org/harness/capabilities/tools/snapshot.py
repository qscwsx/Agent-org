'''按步骤固定可见工具与两套 Schema。渲染提示词不改变调用资格。'''

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from uuid import uuid4

from .batch import BatchHook
from .contracts import SkillSpec, ToolSpec
from .presentation import tool_instructions
from .schema import validation_schema
from .validation import RUNTIME_FIELDS


@dataclass(frozen=True)
class ToolNotes:
    """运行时为本步提供的附加信息。例如 ToolNotes((), (), '') 表示无附加说明。"""

    skills: tuple[SkillSpec, ...]
    catalog: tuple[tuple[str, str], ...]
    environment: str


@dataclass(frozen=True)
class ToolSnapshot:
    """固定一次模型请求及其批次的身份和字段。例如 snapshot = host.snapshot(state=quote)。"""

    owner: object
    specs: tuple[ToolSpec, ...]
    skills: tuple[SkillSpec, ...] = ()
    catalog: tuple[tuple[str, str], ...] = ()
    environment: str = ''
    binding: object | None = field(default=None, repr=False, compare=False)

    step_id: str = field(default_factory=lambda: uuid4().hex)
    registrations: Mapping[str, object] = field(default_factory=dict, repr=False)
    run_id: str | None = None
    hooks: tuple[BatchHook, ...] = field(default=(), repr=False)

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

    def instructions(self, *, strict: bool = False) -> str:
        """按已固定的发布字段渲染说明。例如 snapshot.instructions(strict=True)。"""
        return tool_instructions(self, strict=strict)
