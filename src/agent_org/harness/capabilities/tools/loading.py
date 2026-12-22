'''装配 Harness 内的技能与插件公共目录，兼容宿主显式指定的旧版清单。'''

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import ExitStack
from functools import wraps
import inspect
import json
from pathlib import Path

from ...plugin_metadata import validate_plugin_metadata
from ..plugins.loader import _Plugin, plugin_file, read_plugin
from ..plugins.manager import PluginBindings
from ..skills.loader import directory_skills
from .catalog import plugin_documents
from .extensions import ToolExtensions
from .plugins import ToolPluginManifest
from .registry import ToolRegistry


CAPABILITIES_ROOT: Path = Path(__file__).resolve().parents[1]


def _host_entry(function: Callable) -> Callable:
    """显式传入的普通函数可由多个宿主共用，为每个宿主分开缓存参数约束。"""
    if getattr(function, '_tool_backend', None) is not None:
        # 有后端的声明在创建 ToolSpec 时会单独装配。
        return function

    @wraps(function)
    def entry(*args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)

    return entry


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
                self.plugins.register([_host_entry(function) for function in functions])
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        '''所有私有作用域退出后释放公共资源。例如 catalog.close()。'''
        self.plugins.closed = True
        self.resources.close()
        self.registry.release()

    def _index_skills(self, root: Path, plugin_id: str | None = None) -> tuple[str, ...]:
        '''登记目录下的技能，返回名称供插件开关使用。例如 _index_skills(root, 'office')。'''
        names: list[str] = []
        for skill in directory_skills(root, plugin_id=plugin_id):
            if skill.id in self.skills:
                raise ValueError(f'Duplicate Skill ID: {skill.id}')
            self.skills[skill.id] = skill
            names.append(skill.id)
        return tuple(names)

    def _discover_packages(self) -> None:
        '''索引独立技能与插件内的技能。示例：宿主初始化时执行 _discover_packages()。

        插件清单只提供归属和目录信息，扫描阶段不导入插件的工具实现。
        '''
        self._index_skills(CAPABILITIES_ROOT / 'skills')
        plugins = CAPABILITIES_ROOT / 'plugins'
        for path in sorted(plugins.glob('*/plugin.json')):
            manifest_path = plugin_file(plugins, path)
            data = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
            if not isinstance(data, dict):
                raise ValueError(f'无效的插件清单：{path}')
            identifier = data.get('id')
            if not isinstance(identifier, str) or not identifier.strip():
                raise ValueError(f'插件清单缺少有效 ID：{path}')
            validate_plugin_metadata(identifier, data.get('name'), data.get('description'))
            names = self._index_skills(path.parent / 'skills', identifier)
            manifest = ToolPluginManifest(
                id=identifier,
                name=data['name'],
                description=data['description'],
                version=data.get('version', '1'),
                skills=names,
            )
            self.plugins.register_plugin(manifest, (), skill_ids=names)

    def discover(self) -> None:
        '''扫描一次公共插件与 Skill 目录。例如初始化时调用 catalog.discover()。'''
        if self.skills_directory is None:
            self._discover_packages()
            return
        # 显式传入的旧版可信目录保持原有装配规则，不与包内同名条目混合。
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
