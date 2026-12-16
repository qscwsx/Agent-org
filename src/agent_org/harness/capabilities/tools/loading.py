'''装配公共工具目录，保留宿主指定的旧版 Skill 和常驻插件目录接入方式。'''

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import ExitStack
import inspect
from pathlib import Path

from ..plugins.loader import _Plugin, read_plugin
from ..plugins.manager import PluginBindings
from .catalog import plugin_documents
from .extensions import ToolExtensions
from .registry import ToolRegistry


class ToolCatalog:
    '''宿主只读公共目录。例如 catalog = ToolCatalog(None, None)，退出时调用 close()。'''

    def __init__(self, directory: str | Path | None, functions: Sequence[Callable] | None) -> None:
        '''从可信目录或显式函数装配公共定义。例如 ToolCatalog(None, [echo])。'''
        self.skills_directory: Path | None = (
            Path(directory).resolve() if directory is not None else None
        )
        if self.skills_directory is not None and not self.skills_directory.is_dir():
            raise FileNotFoundError(self.skills_directory)
        self.registry: ToolRegistry = ToolRegistry()
        self.extensions: ToolExtensions = ToolExtensions()
        self.resources: ExitStack = ExitStack()
        self.plugins: PluginBindings = PluginBindings(self)
        self.session_plugins: list[_Plugin] = []
        self.skills: dict[str, _Plugin] = {}
        self.resources.callback(self.plugins.close)
        try:
            if functions is None:
                self.discover()
            else:
                if any(
                    not inspect.isfunction(f) or inspect.iscoroutinefunction(f) for f in functions
                ):
                    raise TypeError('工具入口必须是同步函数')
                self.plugins.register(functions)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        '''所有私有作用域退出后释放公共资源。例如 catalog.close()。'''
        self.plugins.closed = True
        self.resources.close()
        self.registry.release()

    def discover(self) -> None:
        '''扫描一次公共插件与 Skill 目录。例如初始化时调用 catalog.discover()。'''
        # 仅显式指定的旧目录使用文件发现。包内工具由宿主从唯一的内置清单装配。
        if self.skills_directory is None:
            return
        common = sorted((self.skills_directory / "common").glob("*/plugin.json"))
        common_manifest = self.skills_directory / "common" / "plugin.json"
        if common_manifest.is_file():
            common.insert(0, common_manifest)
        optional = sorted(
            path
            for path in self.skills_directory.glob("*/plugin.json")
            if path.parent.name != "common"
        )
        seen: set[str] = set()
        common_plugins: list[_Plugin] = []
        for paths, is_common in ((common, True), (optional, False)):
            for path in paths:
                documents = plugin_documents(path) if is_common else [None]
                for document in documents:
                    plugin = read_plugin(path, is_common=is_common, document=document)
                    if plugin.id in seen:
                        raise ValueError(f"Duplicate plugin ID: {plugin.id}")
                    seen.add(plugin.id)
                    if is_common:
                        common_plugins.append(plugin)
                    else:
                        self.skills[plugin.id] = plugin
                        if plugin.manifest is not None:
                            self.plugins.register_plugin(
                                plugin.manifest, (), skill_ids=(plugin.id,)
                            )
        for plugin in common_plugins:
            self.plugins.install(plugin)
