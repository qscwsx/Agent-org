'''维护会话内的插件开关、私有登记及停用检查。'''
from __future__ import annotations

from collections import ChainMap
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING

from .capabilities.plugins.manager import PluginRecord, describe_plugin
from .capabilities.tools.catalog import plugin_enabled
from .capabilities.tools.contracts import ToolSpec, tool_spec
from .capabilities.tools.plugins import ToolPluginManifest

if TYPE_CHECKING:
    from .tool_scope import ToolScope
    from .plugin_access import PluginAccess


class PluginBindings:
    """在公共目录上叠加本地登记和开关，借用 scope 管理工具的调用资格。

    access 包含公共记录和权限。hidden_builtins 是禁止的内置工具集合。
    例如 PluginBindings(scope, access, frozenset()) 不额外隐藏内置工具。
    """

    def __init__(
        self, scope: ToolScope, access: PluginAccess, hidden_builtins: frozenset[str],
    ) -> None:
        self._scope: ToolScope = scope
        self._access: PluginAccess = access
        self._hidden_builtins: frozenset[str] = hidden_builtins
        self._private: dict[str, PluginRecord] = {}
        self._plugins: Mapping[str, PluginRecord] = ChainMap(self._private, access.entries)
        access.entries = self._plugins
        self._legacy_enabled: dict[str, bool] = {}
        self._lock = scope._lock

    def close(self) -> None:
        '''释放私有登记。例如 close() 保留公共目录。'''
        self._private.clear()

    def hidden(self, loaded: frozenset[str]) -> set[str]:
        '''按 loaded 中仍生效的绑定计算应隐藏的名称。例如 hidden(frozenset()) 隐藏全部配套工具。'''
        hidden = set(self._hidden_builtins)
        for row in self._plugins.values():
            if row.gated:
                offered = {name for key in loaded for name in row.bindings.get(key, ())}
                hidden.update(set(row.names) - offered)
        return hidden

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
        registration = describe_plugin(manifest, specs, lazy, before_disable, skill_ids)
        names = registration.names
        with self._lock, self._scope.registry.domain.lock:
            if manifest.id in self._plugins:
                raise ValueError('DUPLICATE_TOOL_PLUGIN: ' + manifest.id)
            occupied = {name for row in self._plugins.values() for name in row.names}
            if occupied.intersection(names):
                raise ValueError(
                    'Duplicate tool name: ' + ', '.join(sorted(occupied.intersection(names)))
                )
            self._private[manifest.id] = registration
            try:
                disabled = self._selection(self._access.enabled, self._legacy_enabled)
                remove = self._scope.register_tools(specs)
            except BaseException:
                self._private.pop(manifest.id)
                raise
            self._scope.disabled = disabled

        def dispose() -> None:
            '''原子撤销本次插件；示例：插件资源关闭时调用，不影响后来的同名注册。'''
            with self._lock, self._scope.registry.domain.lock:
                if self._plugins.get(manifest.id) is registration:
                    if not self._scope.closed:
                        self._check_removal(set(registration.names), plugin_ids={manifest.id})
                    remove()
                    self._private.pop(manifest.id)
                    self._scope.disabled = self._selection(
                        self._access.enabled, self._legacy_enabled,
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
        if retiring and self._scope.busy(removed):
            raise ValueError('PLUGIN_BUSY: 工具仍在执行，请等待完成后再关闭插件。')
        for row in self._plugins.values():
            selected = bool(removed.intersection(row.names)) or row.manifest.id in (
                plugin_ids or set()
            )
            if selected and not row.gated and row.before_disable is not None:
                row.before_disable()

    def details(self) -> dict[str, dict[str, object]]:
        """仅投影获准目录的元数据。例如 details()['office'] 不包含代码或文件路径。"""
        return {
            key: {
                'name': row.manifest.name,
                'description': row.manifest.description,
                'skills': row.skill_ids,
                'bindings': dict(row.bindings),
            }
            for key, row in self._plugins.items() if row.gated and self._access.allows(key)
        }

    def validate_members(self) -> None:
        '''试算插件装配后的完整性。例如 plugins.validate_members() 失败时撤销装配。'''
        names = {spec.name for spec in self._scope.registry.specs()}
        for row in self._plugins.values():
            members = set(row.eager_names)
            if members & names and members - names:
                raise ValueError('PLUGIN_REGISTRATION_INCOMPLETE: ' + row.manifest.id)

    @contextmanager
    def configure(
        self,
        enabled: Mapping[str, bool] | None,
        *,
        legacy_tools: Mapping[str, bool] | None = None,
    ) -> Iterator[tuple[str, ...]]:
        '''暂存 enabled 与可选 legacy_tools，None 保留原开关，产出撤权的技能 ID。

        例如 with bindings.configure(flags) as retired，在块中试算目录。失败时恢复原配置。
        '''
        scope = self._scope
        with self._lock, self._scope.registry.domain.lock:
            if scope.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            legacy = dict(self._legacy_enabled if legacy_tools is None else legacy_tools)
            if enabled is None:
                enabled = self._access.enabled
            disabled = self._selection(enabled, legacy)
            self._check_removal(
                set(disabled - scope.disabled),
                retiring=False,
                plugin_ids={
                    identifier
                    for identifier in self._plugins
                    if enabled.get(identifier) is False
                    and self._access.enabled.get(identifier) is not False
                },
            )
            previous = scope.disabled
            previous_plugins = self._access.enabled
            self._access.enabled = dict(enabled)
            scope.disabled = disabled
            try:
                # 试算只检查候选配置，不激活 Skill，也不替换当前步骤。
                yield tuple(
                    key for row in self._plugins.values()
                    if row.gated and enabled.get(row.manifest.id) is False
                    for key in row.skill_ids
                )
            except BaseException:
                scope.disabled = previous
                self._access.enabled = previous_plugins
                raise
            # 只有提交成功才换代，先禁用再启用也不能恢复旧请求。
            scope.registry.renew(previous ^ disabled)
            self._legacy_enabled = legacy

    def restrict_tools(
        self,
        allowed: Collection[str],
        *,
        transform: Callable[[Callable], Callable] | None = None,
    ) -> None:
        """收紧本 Worker 的工具范围。例如 state.restrict_tools(['skill']) 仅保留 Skill 入口。"""
        scope = self._scope
        with self._lock, self._scope.registry.domain.lock:
            allowed = set(allowed)
            current = {spec.name for spec in scope.registry.specs()}
            for row in self._plugins.values():
                members = set(row.eager_names) & current
                if members & allowed and members - allowed:
                    raise ValueError('PLUGIN_SELECTION_INCOMPLETE: ' + row.manifest.id)
            self._check_removal(current - allowed)
            scope.restrict(allowed, transform)
