'''从 Harness 包内清单装配内置工具，沿用现有的工具 ID 和 Worker 开关。'''

from __future__ import annotations

from collections.abc import Iterator
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

from ..catalog import manifest_from_document, plugin_documents
from ..contracts import ToolSpec
from ..plugins import ToolPluginManifest

if TYPE_CHECKING:
    from ..loading import ToolCatalog


MANIFEST: Path = Path(__file__).with_name('manifest.json')


def _definitions(*, include_common: bool) -> Iterator[tuple[ToolPluginManifest, ToolSpec]]:
    """独立目录和宿主使用同一份清单、插件身份和包装函数。"""
    from agent_org.sandbox.session import TOOL_OPERATIONS
    from .sandbox import bind_sandbox_tool

    for row in plugin_documents(MANIFEST):
        manifest = manifest_from_document(row)
        name = manifest.tools[0].id
        # 沙箱依赖由实际操作映射决定，目录名只说明工具的功能分组。
        protected = name in TOOL_OPERATIONS
        if not protected and not include_common:
            continue
        module = import_module(f".{row['module']}", __package__)
        function = getattr(module, name)
        if protected:
            function = bind_sandbox_tool(function)
        yield manifest, ToolSpec.from_function(function, plugin_id=manifest.id)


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
