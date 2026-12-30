'''读取目录插件元数据和本插件的技能绑定，发现时不执行工具代码。'''
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from types import MappingProxyType

import yaml

from ...plugin_metadata import validate_plugin_metadata
from ..sources import plugin_file
from ..tools.plugins import ToolPluginManifest


@dataclass(frozen=True)
class Package:
    '''目录清单及完整 Skill 名到本插件工具名的映射。'''

    root: Path
    manifest: ToolPluginManifest
    bindings: Mapping[str, tuple[str, ...]]


class _ManifestLoader(yaml.SafeLoader):
    '''禁止 YAML 重复键静默替换绑定。'''

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value):
            raise ValueError('DUPLICATE_PLUGIN_KEY')
        return mapping


def _bindings(identifier: str, declarations: object) -> Mapping[str, tuple[str, ...]]:
    if not isinstance(declarations, dict):
        raise ValueError('INVALID_SKILL_BINDINGS: ' + identifier)
    bindings: dict[str, tuple[str, ...]] = {}
    for name, fields in declarations.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(fields, dict):
            raise ValueError(f'INVALID_SKILL_BINDING: {identifier}/{name}')
        tools = fields.get('tools', [])
        if (
            not isinstance(tools, list)
            or any(not isinstance(tool, str) or not tool.strip() for tool in tools)
            or len(tools) != len(set(tools))
        ):
            raise ValueError(f'INVALID_TOOL_BINDING: {identifier}/{name}')
        bindings[f'{identifier}/{name}'] = tuple(tools)
    return MappingProxyType(bindings)


def packages(root: Path) -> Iterator[Package]:
    '''扫描 root 下一级目录。例如 packages(root) 逐项返回清单，双清单拒绝装配。'''
    for folder in sorted(root.glob('*')):
        paths = [p for p in (folder / 'plugin.yaml', folder / 'plugin.json') if p.is_file()]
        if not paths:
            continue
        if len(paths) > 1:
            raise ValueError(f'AMBIGUOUS_PLUGIN_MANIFEST: {folder}')
        path = plugin_file(root.resolve(), paths[0])
        text = path.read_text(encoding='utf-8-sig')
        modern = path.suffix == '.yaml'
        data = yaml.load(text, Loader=_ManifestLoader) if modern else json.loads(text)
        if not isinstance(data, dict):
            raise ValueError(f'无效的插件清单：{path}')
        identifier = data.get('id')
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError(f'插件清单缺少有效 ID：{path}')
        validate_plugin_metadata(identifier, data.get('name'), data.get('description'))
        manifest = ToolPluginManifest(
            identifier, data['name'], data['description'], version=data.get('version', '1'),
        )
        directory = path.parent / 'skills'
        if not directory.resolve().is_relative_to(path.parent):
            raise ValueError(f'技能目录超出指定范围：{directory}')
        yield Package(
            directory, manifest, _bindings(identifier, data.get('skills', {}) if modern else {}),
        )
