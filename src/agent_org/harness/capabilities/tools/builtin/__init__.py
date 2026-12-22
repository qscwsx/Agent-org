'''从 Harness 包内清单装配内置工具，沿用现有的工具 ID 和 Worker 开关。'''

from __future__ import annotations

from collections.abc import Iterator
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

from agent_org.harness import configuration as cfg
from ..catalog import manifest_from_document, plugin_documents
from ..contracts import ToolSpec
from ..plugins import ToolPluginManifest
from ..schema import function_to_tool

if TYPE_CHECKING:
    from ..loading import ToolCatalog


MANIFEST: Path = Path(__file__).with_name('manifest.json')


def _definitions(*, include_common: bool) -> Iterator[tuple[ToolPluginManifest, ToolSpec]]:
    """独立目录和宿主使用同一份清单、插件身份和包装函数。"""
    for row in plugin_documents(MANIFEST):
        manifest = manifest_from_document(row)
        name = manifest.tools[0].id
        module = import_module(f".{row['module']}", __package__)
        function = getattr(module, name)
        if not include_common and not getattr(function, 'requires_sandbox', False):
            continue
        spec = ToolSpec.from_function(function, plugin_id=manifest.id)
        if getattr(function, 'requires_sandbox', False):
            spec.function.builtin_sandbox = True
            spec.function.redact_arguments = False
        if name == 'powershell' and not cfg.JOB_NO_CHANGE_ENABLED:
            schema = function_to_tool(spec.function)['function']['parameters']
            schema['properties'].pop('no_change_timeout_seconds')
            spec.function.mcp_input_schema = schema
        yield manifest, spec


def sandbox_definitions() -> tuple[ToolSpec, ...]:
    """加载八个沙箱工具定义，不连接会话，不需要宿主或 Worker。

    例如 ToolAdapter(sandbox_definitions()).snapshot() 返回仅含沙箱工具的目录。
    """
    return tuple(spec for _, spec in _definitions(include_common=False))


def register_builtins(catalog: ToolCatalog, *, include_common: bool) -> None:
    """向 catalog 注册清单定义，撤销句柄由目录持有。

    例如 register_builtins(catalog, include_common=True) 同时装配常驻工具。
    关键字 include_common 为 False 时只注册沙箱工具。
    """
    for manifest, spec in _definitions(include_common=include_common):
        catalog.resources.callback(catalog.plugins.register_plugin(manifest, (spec,)))
