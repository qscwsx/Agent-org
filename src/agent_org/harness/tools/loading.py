'''发现本地插件，装配公共目录与各 Worker 的插件选择。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
import importlib.util
import inspect
import json
from pathlib import Path
import sys
from threading import RLock
from typing import TYPE_CHECKING
from uuid import uuid4

from ..plugin_metadata import validate_plugin_metadata
from .catalog import manifest_from_document, plugin_documents, plugin_enabled
from .contracts import ToolSpec, tool_spec
from .extensions import ToolExtensions
from .plugins import ToolPluginManifest
from .registry import ToolRegistry
from .scope import register_group

if TYPE_CHECKING:
    from ..runtime import WorkerRuntime


DEFAULT_SKILLS_DIRECTORY: Path = Path(__file__).resolve().parents[4] / "tools"


@dataclass(frozen=True)
class _Plugin:
    '''已校验的目录插件；示例：read_plugin(path) 返回该索引记录。'''

    id: str
    name: str
    description: str
    root: Path
    skill: Path | None
    registry_path: Path | None
    function_names: tuple[str, ...]
    instructions: tuple[tuple[str, Path], ...] = ()
    dependencies: tuple[tuple[str, tuple[str, ...]], ...] = ()
    manifest: ToolPluginManifest | None = None
    before_disable: str = ''


@dataclass(frozen=True)
class _BoundPlugin:
    '''保存同一插件的成员与停用检查；示例：由 register_plugin 注册并返回整组撤销句柄。'''

    manifest: ToolPluginManifest
    names: tuple[str, ...]
    eager_names: tuple[str, ...]
    before_disable: Callable[[], None] | None
    skill_ids: tuple[str, ...] = ()


def read_plugin(path: Path, *, is_common: bool = False, document: dict | None = None) -> _Plugin:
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
    if not is_common and " ".join(data["id"].split()).casefold() == "list all":
        raise ValueError('Plugin ID "list all" is reserved for Skill listing')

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
    return _Plugin(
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


def plugin_file(plugin: _Plugin, path: Path) -> Path:
    '''再次核对文件归属。例如 plugin_file(plugin, path) 返回真实文件。'''
    resolved = path.resolve()
    if not resolved.is_relative_to(plugin.root):
        raise ValueError(f"Plugin file is outside its root: {path}")
    if not resolved.is_file():
        raise FileNotFoundError(path)
    return resolved


class PluginBindings:
    '''一组已装配的插件。例如 state.plugins.configure_plugins({'builtin.skills': False})。'''

    def __init__(self, catalog: ToolCatalog, worker: WorkerRuntime | None = None) -> None:
        '''公共装配或私有装配。例 PluginBindings(catalog, worker) 继承公共清单。'''
        self.catalog: ToolCatalog = catalog
        self.worker: WorkerRuntime | None = worker
        self._plugins: dict[str, _BoundPlugin] = (
            catalog.plugins._plugins.copy() if worker is not None else {}
        )
        self._plugin_enabled: dict[str, bool] = {}
        self._legacy_enabled: dict[str, bool] = {}
        self._lock = worker.scope._lock if worker is not None else RLock()
        self._owned_modules: set[str] = set()
        self.closed: bool = False

    def close(self) -> None:
        '''解除本实例持有的导入引用。例如所有工具退出后调用 plugins.close()。'''
        self.closed = True
        for name in tuple(sys.modules):
            if name.partition('.')[0] in self._owned_modules:
                sys.modules.pop(name, None)
        self._owned_modules.clear()
        self._plugins.clear()

    def register(self, specs: Sequence[ToolSpec | Callable]) -> Callable[[], None]:
        '''将公共或私有定义提交至对应注册表。例如 remove = plugins.register([echo])。'''
        if self.worker is not None:
            return self.worker.scope.register_tools(specs)
        return register_group(self.catalog.registry, specs, self.catalog.extensions)

    def install(
        self,
        plugin: _Plugin,
        *,
        skill_content: str | None = None,
    ) -> Callable[[], None]:
        '''加载已检查的目录插件。例如 plugins.install(plugin) 返回按本次注册撤销的函数。'''
        # 导入前重新检查路径，避免索引后的路径变动。
        if plugin.registry_path is None:
            raise ValueError('TOOL_PLUGIN_ENTRY_REQUIRED')
        plugin_file(plugin, plugin.registry_path)
        module_name = f"_agent_tool_{uuid4().hex}"
        spec = importlib.util.spec_from_file_location(
            module_name,
            plugin.registry_path,
            submodule_search_locations=[str(plugin.registry_path.parent)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load tool entry: {plugin.registry_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            bind = getattr(module, "bind_tool_adapter", None)
            if self.worker is None and (bind or plugin.before_disable):
                # 兼容插件可能在模块变量中保存会话；只在所属 Worker 中绑定。
                self.catalog.session_plugins.append(plugin)
                sys.modules.pop(module_name, None)
                return lambda: None
            if bind is not None:
                if not inspect.isfunction(bind) or inspect.iscoroutinefunction(bind):
                    raise TypeError("bind_tool_adapter must be a synchronous Python function")
                bind(self.worker)
            self._owned_modules.add(module_name)
            functions = []
            for name in plugin.function_names:
                function = getattr(module, name)
                if not inspect.isfunction(function) or inspect.iscoroutinefunction(function):
                    raise TypeError(f"Tool entry must be a synchronous Python function: {name}")
                functions.append(function)
            instructions = {
                name: plugin_file(plugin, path).read_text(encoding='utf-8')
                for name, path in plugin.instructions
            }
            dependencies = dict(plugin.dependencies)
            specs = tuple(
                replace(
                    tool_spec(function, plugin_id=plugin.id),
                    instructions=instructions.get(function.__name__, ''),
                    requires_tools=dependencies.get(function.__name__, ()),
                )
                for function in functions
            )
            if skill_content is not None and self.worker is not None:
                self.worker.skills.validate_content(skill_content, specs)
            if plugin.manifest is not None:
                hook = getattr(module, plugin.before_disable) if plugin.before_disable else None
                return self.register_plugin(plugin.manifest, specs, before_disable=hook)
            return self.register(specs)
        except Exception:
            for name in list(sys.modules):
                if name == module_name or name.startswith(module_name + "."):
                    sys.modules.pop(name, None)
            raise

    def register_plugin(
        self,
        manifest: ToolPluginManifest,
        tools: Sequence[ToolSpec | Callable],
        *,
        before_disable: Callable[[], None] | None = None,
        lazy_tools: Sequence[ToolSpec | Callable] = (),
        skill_ids: Sequence[str] = (),
    ) -> Callable[[], None]:
        '''登记完整插件及其即刻可用工具；示例：register_plugin(manifest, specs)。

        按需 Skill 的成员由 manifest 声明，加载时仍复用同一插件选择。撤销句柄只移除本次注册。
        '''
        specs = tuple(tool_spec(tool, plugin_id=manifest.id) for tool in tools)
        lazy = tuple(tool_spec(tool, plugin_id=manifest.id) for tool in lazy_tools)
        actual = tuple(spec.name for spec in (*specs, *lazy))
        names = tuple(info.id for info in manifest.tools) or actual
        if (
            set(actual) != set(names)
            or len(actual) != len(set(actual))
            or before_disable is not None
            and (not callable(before_disable) or inspect.iscoroutinefunction(before_disable))
        ):
            raise ValueError('INVALID_TOOL_PLUGIN_CONTRIBUTION: ' + manifest.id)
        with self._lock:
            if manifest.id in self._plugins:
                raise ValueError('DUPLICATE_TOOL_PLUGIN: ' + manifest.id)
            occupied = {name for row in self._plugins.values() for name in row.names}
            if occupied.intersection(names):
                raise ValueError(
                    'Duplicate tool name: ' + ', '.join(sorted(occupied.intersection(names)))
                )
            registration = _BoundPlugin(
                manifest,
                names,
                tuple(spec.name for spec in specs),
                before_disable,
                tuple(skill_ids),
            )
            self._plugins[manifest.id] = registration
            try:
                disabled = self._selection(self._plugin_enabled, self._legacy_enabled)
                remove = self.register(specs)
            except BaseException:
                self._plugins.pop(manifest.id)
                raise
            if self.worker is not None:
                self.worker.scope.disabled = disabled

        def dispose() -> None:
            '''原子撤销本次插件；示例：插件资源关闭时调用，不影响后来的同名注册。'''
            with self._lock:
                if self._plugins.get(manifest.id) is registration:
                    if not self.closed and (self.worker is None or not self.worker.closed):
                        self._check_removal(set(registration.names), plugin_ids={manifest.id})
                    remove()
                    self._plugins.pop(manifest.id)
                    if self.worker is not None:
                        self.worker.scope.disabled = self._selection(
                            self._plugin_enabled,
                            self._legacy_enabled,
                        )

        return dispose

    def _selection(self, enabled: Mapping[str, bool], legacy: Mapping[str, bool]) -> frozenset[str]:
        '''把插件选择投影到内部函数名单；示例：_selection({'builtin.shell': False}, {})。'''
        disabled = {name for name, value in legacy.items() if not value}
        for row in self._plugins.values():
            selected = plugin_enabled(row.manifest, dict(enabled), dict(legacy))
            if row.manifest.id not in enabled and not row.manifest.tools:
                states = {legacy.get(name, True) for name in row.names}
                if len(states) > 1:
                    raise ValueError('PLUGIN_SELECTION_INCOMPLETE: ' + row.manifest.id)
                selected = next(iter(states), True)
            disabled.difference_update(row.names)
            if not selected:
                disabled.update(row.names)
        return frozenset(disabled)

    def _check_removal(
        self,
        removed: set[str],
        *,
        plugin_ids: set[str] | None = None,
        retiring: bool = True,
    ) -> None:
        '''撤销前检查在途调用和插件资源；示例：配置事务在同一锁内检查并发布。'''
        if retiring and self.worker is not None and self.worker.scope.busy(removed):
            raise ValueError('PLUGIN_BUSY: 工具仍在执行，请等待完成后再关闭插件。')
        for row in self._plugins.values():
            selected = bool(removed.intersection(row.names)) or row.manifest.id in (
                plugin_ids or set()
            )
            if selected and row.before_disable is not None:
                row.before_disable()

    def skill_allowed(self, identifier: str) -> bool:
        '''核对所属插件。例如 plugins.skill_allowed('tax') 决定能否加载。'''
        return all(
            self._plugin_enabled.get(row.manifest.id) is not False
            for row in self._plugins.values()
            if identifier in row.skill_ids
        )

    def validate_members(self) -> None:
        '''试算插件装配后的完整性。例如 plugins.validate_members() 失败时撤销装配。'''
        if self.worker is None:
            return
        names = {spec.name for spec in self.worker.scope.registry.specs()}
        for row in self._plugins.values():
            members = set(row.eager_names)
            if members & names and members - names:
                raise ValueError('PLUGIN_REGISTRATION_INCOMPLETE: ' + row.manifest.id)

    def configure_plugins(
        self,
        enabled: Mapping[str, bool],
        *,
        legacy_tools: Mapping[str, bool] | None = None,
    ) -> None:
        '''替换插件开关。例如 configure_plugins({'builtin.skills': False}) 只关闭读取入口。'''
        if self.worker is None:
            raise ValueError('WORKER_SCOPE_UNAVAILABLE')
        scope = self.worker.scope
        with self._lock:
            if scope.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            legacy = dict(self._legacy_enabled if legacy_tools is None else legacy_tools)
            disabled = self._selection(enabled, legacy)
            self._check_removal(
                set(disabled - scope.disabled),
                retiring=False,
                plugin_ids={
                    identifier
                    for identifier in self._plugins
                    if enabled.get(identifier) is False
                    and self._plugin_enabled.get(identifier) is not False
                },
            )
            previous = scope.disabled
            previous_plugins = self._plugin_enabled
            self._plugin_enabled = dict(enabled)
            scope.disabled = disabled
            try:
                # 试算只检查候选配置，不激活 Skill，也不替换当前步骤。
                self.worker.validate_catalog()
            except BaseException:
                scope.disabled = previous
                self._plugin_enabled = previous_plugins
                raise
            if previous != disabled or previous_plugins != self._plugin_enabled:
                scope.revision += 1
            self._legacy_enabled = legacy

    def configure_tools(self, enabled: Mapping[str, bool]) -> None:
        '''兼容逐工具开关。例如 configure_tools({'echo': False}) 保留现有插件开关。'''
        with self._lock:
            self.configure_plugins(self._plugin_enabled, legacy_tools=enabled)

    def restrict_tools(
        self,
        allowed: Collection[str],
        *,
        transform: Callable[[Callable], Callable] | None = None,
    ) -> None:
        """收紧本 Worker 的工具范围。例如 state.restrict_tools(['skill']) 仅保留 Skill 入口。"""
        if self.worker is None:
            raise ValueError('WORKER_SCOPE_UNAVAILABLE')
        scope = self.worker.scope
        with self._lock:
            allowed = set(allowed)
            current = {spec.name for spec in scope.registry.specs()}
            for row in self._plugins.values():
                members = set(row.eager_names) & current
                if members & allowed and members - allowed:
                    raise ValueError('PLUGIN_SELECTION_INCOMPLETE: ' + row.manifest.id)
            self._check_removal(current - allowed)
            scope.restrict(allowed, transform)


class ToolCatalog:
    '''宿主只读公共目录。例如 catalog = ToolCatalog(None, None)，退出时调用 close()。'''

    def __init__(self, directory: str | Path | None, functions: Sequence[Callable] | None) -> None:
        '''从可信目录或显式函数装配公共定义。例如 ToolCatalog(None, [echo])。'''
        self.skills_directory: Path = (
            DEFAULT_SKILLS_DIRECTORY if directory is None else Path(directory).resolve()
        )
        if directory is not None and not self.skills_directory.is_dir():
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
