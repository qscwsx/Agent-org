'''读取可信目录的插件清单，校验 Skill 正文、工具入口和说明文件的路径。'''

from __future__ import annotations

from ..sources import DirectoryEntry
import json
from collections.abc import Iterator
from pathlib import Path

from ...plugin_metadata import validate_plugin_metadata
from ..tools.catalog import manifest_from_document, plugin_documents
from ..tools.plugins import ToolPluginManifest


def read_plugin(path: Path, *, is_common: bool = False, document: dict | None = None) -> DirectoryEntry:
    '''读取且校验目录元数据；示例：read_plugin(path, is_common=True)。'''
    data = document if document is not None else json.loads(path.read_text(encoding="utf-8"))
    fields = ("id",)
    if not is_common:
        fields += ("skill",)
    if not isinstance(data, dict) or any(
        not isinstance(data.get(field), str) or not data[field].strip() for field in fields
    ):
        raise ValueError(f"Plugin manifest requires non-empty string fields {fields}: {path}")
    validate_plugin_metadata(data['id'], data.get('name'), data.get('description'))
    if "skill" in data and (not isinstance(data["skill"], str) or not data["skill"].strip()):
        raise ValueError(f"Plugin skill must be a non-empty string when provided: {path}")
    names = data.get("function_name", [])
    if isinstance(names, str):
        names = [names]
    if (
        not isinstance(names, list)
        or (is_common and not names)
        or any(not isinstance(name, str) or not name.isidentifier() for name in names)
        or len(names) != len(set(names))
    ):
        raise ValueError(f"function_name requires a name or, for common, distinct names: {path}")
    if names and (
        not isinstance(data.get('registry_path'), str) or not data['registry_path'].strip()
    ):
        raise ValueError('Tool plugin requires registry_path')

    # 将清单路径限定在插件根目录内，并要求目标文件存在。
    def relative_file(value: str) -> Path:
        '''限定在插件目录内。例如 relative_file('skill.md') 返回已核实的路径。'''
        root = path.parent.resolve()
        result = (root / value).resolve()
        if Path(value).is_absolute() or not result.is_relative_to(root):
            raise ValueError(f"Plugin path must be relative to its root: {value}")
        if not result.is_file():
            raise FileNotFoundError(result)
        return result

    instructions = data.get('tool_instructions', {})
    dependencies = data.get('tool_dependencies', {})
    if (
        not isinstance(instructions, dict)
        or not isinstance(dependencies, dict)
        or set(instructions) - set(names)
        or set(dependencies) - set(names)
        or any(not isinstance(value, str) or not value.strip() for value in instructions.values())
        or any(
            not isinstance(value, list)
            or any(not isinstance(name, str) or not name for name in value)
            for value in dependencies.values()
        )
    ):
        raise ValueError('INVALID_TOOL_DOCUMENTATION')
    if not is_common and instructions:
        raise ValueError('SKILL_DOCUMENTATION_MUST_BE_IN_SKILL')
    hook = data.get('before_disable', '')
    if not isinstance(hook, str) or hook and not hook.isidentifier():
        raise ValueError('INVALID_PLUGIN_DISABLE_HOOK')
    manifest = None
    if is_common or not names:
        manifest = (
            manifest_from_document(data)
            if 'tool_metadata' in data
            else ToolPluginManifest(
                data['id'],
                data['name'],
                data['description'],
                version=data.get('version', '1'),
                skills=() if is_common else (data['id'],),
            )
        )
    return DirectoryEntry(
        id=data["id"],
        name=data["name"],
        description=data["description"],
        root=path.parent.resolve(),
        skill=relative_file(data["skill"]) if "skill" in data else None,
        registry_path=relative_file(data["registry_path"]) if names else None,
        function_names=tuple(names),
        instructions=tuple((name, relative_file(value)) for name, value in instructions.items()),
        dependencies=tuple((name, tuple(value)) for name, value in dependencies.items()),
        manifest=manifest,
        before_disable=hook,
    )


def legacy_entries(root: Path) -> Iterator[tuple[bool, DirectoryEntry]]:
    '''解析显式的可信目录 root。例如 legacy_entries(root) 生成常驻标记和条目。'''
    common = sorted((root / "common").glob("*/plugin.json"))
    common_manifest = root / "common" / "plugin.json"
    if common_manifest.is_file():
        common.insert(0, common_manifest)
    optional = sorted(
        path
        for path in root.glob("*/plugin.json")
        if path.parent.name != "common"
    )
    seen: set[str] = set()
    for paths, is_common in ((common, True), (optional, False)):
        for path in paths:
            documents = plugin_documents(path) if is_common else [None]
            for document in documents:
                plugin = read_plugin(path, is_common=is_common, document=document)
                if plugin.id in seen:
                    raise ValueError(f"Duplicate plugin ID: {plugin.id}")
                seen.add(plugin.id)
                yield is_common, plugin


def directory_source(directory: str | Path | None) -> Path | None:
    '''校验可选的显式目录。例如 directory_source(None) 表示使用默认发现。'''
    if directory is None:
        return None
    root = Path(directory).resolve()
    if not root.is_dir():
        raise FileNotFoundError(directory)
    return root
