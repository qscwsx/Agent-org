'''管理共享工具和 Worker 私有插件的注册、配置及资源释放。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
import importlib.util
import inspect
import sys
from threading import RLock
from typing import TYPE_CHECKING
from uuid import uuid4

from ..tools.catalog import plugin_enabled
from ..tools.contracts import ToolSpec, tool_spec
from ..tools.plugins import ToolPluginManifest
from ..tools.scope import register_group
from .loader import _Plugin, plugin_file

if TYPE_CHECKING:
    from ...runtime import WorkerRuntime
    from ..tools.loading import ToolCatalog


@dataclass(frozen=True)
class _BoundPlugin:
    '''保存同一插件的成员与停用检查；示例：由 register_plugin 注册并返回整组撤销句柄。'''

    manifest: ToolPluginManifest
    names: tuple[str, ...]
    eager_names: tuple[str, ...]
    before_disable: Callable[[], None] | None
    skill_ids: tuple[str, ...] = ()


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
            return self.worker.register_tools(specs)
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
        plugin_file(plugin.root, plugin.registry_path)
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
                name: plugin_file(plugin.root, path).read_text(encoding='utf-8')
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
