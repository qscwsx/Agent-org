'''读取插件及所属工具目录，并兼容旧逐工具选择，不导入工具实现。'''

import json
from pathlib import Path

from .contracts import ToolInfo
from .plugins import ToolPluginManifest
from ...plugin_metadata import validate_plugin_metadata


def plugin_documents(path: Path) -> list[dict]:
    '''展开显式声明的插件集合；示例：plugin_documents(common / 'plugin.json')。'''
    document = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(document, dict):
        raise ValueError('INVALID_PLUGIN_MANIFEST')
    entries = document.get('plugins')
    if entries is None:
        return [document]
    # 集合不继承单插件字段，避免把放错层级的 function_name/skill 静默忽略。
    if (set(document) - {'id', 'name', 'description', 'runtime_tools', 'plugins'}
            or not isinstance(entries, list) or not entries
            or any(not isinstance(row, dict) for row in entries)):
        raise ValueError('INVALID_PLUGIN_COLLECTION')
    validate_plugin_metadata(document.get('id', ''), document.get('name'), document.get('description'))
    return entries


def manifest_from_document(document: dict) -> ToolPluginManifest:
    '''复用统一插件身份与工具目录；示例：manifest_from_document(plugin_documents(path)[0])。'''
    validate_plugin_metadata(document.get('id', ''), document.get('name'), document.get('description'))
    return ToolPluginManifest(
        document['id'], document['name'], document['description'],
        version=document.get('version', '1'), tools=_document_tools(document),
        skills=(document['id'],) if document.get('skill') else (),
    )


def directory_plugins(path: Path) -> tuple[ToolPluginManifest, ...]:
    '''读取同开同关的插件单元；示例：directory_plugins(common / 'plugin.json')。'''
    return tuple(manifest_from_document(row) for row in plugin_documents(path))


def directory_tools(path: Path) -> tuple[ToolInfo, ...]:
    '''读取并核对函数名与目录项；示例：directory_tools(skills / 'common/plugin.json')。'''
    return tuple(tool for row in plugin_documents(path) for tool in _document_tools(row))


def _document_tools(manifest: dict) -> tuple[ToolInfo, ...]:
    '''核对单个插件的函数名单；示例：由 directory_tools 读取，不初始化资源。'''
    names = manifest.get('function_name', [])
    names = [names] if isinstance(names, str) else names
    metadata = manifest.get('tool_metadata')
    if not names and metadata is None:
        return ()
    if metadata is None:
        if len(names) != 1:
            raise ValueError('TOOL_CATALOG_REQUIRED: ' + manifest['id'])
        metadata = {names[0]: {'name': manifest['name'], 'description': manifest['description']}}
    if set(metadata) != set(names):
        raise ValueError('TOOL_CATALOG_MISMATCH: ' + manifest['id'])
    dependencies = manifest.get('tool_dependencies', {})
    return tuple(ToolInfo(name, **metadata[name], requires_tools=tuple(dependencies.get(name, ())))
                 for name in names)


def plugin_enabled(
    manifest: ToolPluginManifest, enabled: dict[str, bool], legacy: dict[str, bool],
    *, default: bool = True,
) -> bool:
    '''读取插件选择并拒绝半组旧配置；示例：plugin_enabled(shell, {}, old_flags)。'''
    if manifest.id in enabled:
        return enabled[manifest.id]
    values = {legacy.get(tool.id, default) for tool in manifest.tools}
    if len(values) > 1:
        raise ValueError('PLUGIN_SELECTION_INCOMPLETE: ' + manifest.id)
    return values.pop() if values else default
