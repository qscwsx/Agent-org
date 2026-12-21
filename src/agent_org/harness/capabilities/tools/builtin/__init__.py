'''从 Harness 包内清单装配内置工具，沿用现有的工具 ID 和 Worker 开关。'''

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

from ..catalog import manifest_from_document, plugin_documents

if TYPE_CHECKING:
    from ..loading import ToolCatalog


MANIFEST: Path = Path(__file__).with_name('manifest.json')


def register_builtins(catalog: ToolCatalog, *, include_common: bool) -> None:
    '''按清单顺序注册内置工具，把撤销句柄交给宿主统一释放。

    例如 register_builtins(catalog, include_common=True) 装配全部内置定义。
    宿主显式提供函数或旧目录时只补充受沙箱约束的定义，仍需 Worker 绑定后才能使用。
    '''
    from agent_org.sandbox.session import TOOL_OPERATIONS
    from ....sandbox_tools import bind_sandbox_tool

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
        catalog.resources.callback(catalog.plugins.register_plugin(manifest, (function,)))
