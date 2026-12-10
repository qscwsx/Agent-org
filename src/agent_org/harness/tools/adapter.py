'''索引插件、按需激活工具，并将批量调用结果关联回原始 ID。'''

from __future__ import annotations

import importlib.util
import inspect
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import ExitStack
from agent_org.harness.log import record, observed, LogWriteError
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event, RLock
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from .. import configuration
from ..context.messages import ToolCall, ToolMessage
from ..plugin_metadata import validate_plugin_metadata
from .operation_contracts import operation_schemas, internal_arguments
from .extensions import ToolExtensions
from .contracts import SkillSpec, ToolSpec, tool_spec
from .registry import ToolRegistry
from .validation import validate_call
from .documentation import render_documentation, strict_tool_examples
from .catalog import plugin_documents, manifest_from_document, plugin_enabled
from .plugins import ToolPluginManifest

if TYPE_CHECKING:
    from agent_org.sandbox import SandboxManager, SandboxSession
    from ..sandbox_tools import SandboxTools


DEFAULT_SKILLS_DIRECTORY: Path = Path(__file__).resolve().parents[4] / "tools"


def diagnostic_arguments(call: ToolCall) -> dict[str, object] | str:
    '''为诊断日志遮蔽标准输入，原生调用仍按原值执行。例如 diagnostic_arguments(stdin_call)。'''
    if call.name != 'write_stdin':
        return call.arguments
    if isinstance(call.arguments, str):
        return '[已省略未解析的输入]'
    return {**call.arguments, 'input': '[已省略输入正文]'}


@dataclass(frozen=True)
class _Plugin:
    '''已校验的目录插件；示例：ToolAdapter._read_plugin(path) 返回该索引记录。'''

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


@dataclass(frozen=True)
class ToolSnapshot:
    """The definitions admitted for one model request and its call batch."""
    owner: object
    specs: tuple[ToolSpec, ...]
    skills: tuple[SkillSpec, ...] = ()
    catalog: tuple[tuple[str, str], ...] = ()
    environment: str = ''
    binding: SandboxTools | None = field(default=None, repr=False, compare=False)

    @property
    def functions(self):
        return [spec.function for spec in self.specs]

    def schemas(self):
        return {spec.name: spec.validation_schema() for spec in self.specs}

    def instructions(self, *, strict: bool = False) -> str:
        '''组装本轮工具说明与可读取的 Skill 目录。示例：snapshot.instructions(strict=True)。'''
        schemas = {spec.name: spec.model_schema()['function']['parameters'] for spec in self.specs}
        for spec in self.specs:
            missing = set(spec.requires_tools) - schemas.keys()
            if missing:
                raise ValueError('TOOL_DEPENDENCY_MISSING: ' + spec.name + ': ' + ', '.join(sorted(missing)))
        sections = ['## 本轮已启用的工具与 Skill']
        if self.environment:
            sections.append(self.environment)
        if strict:
            sections.append('当前为严格参数模式：声明字段须列全；未使用的可选字段用 null。下列示例已转换为本轮格式。')
        for spec in self.specs:
            if spec.instructions:
                sections.append(f'### {spec.name}\n' + render_documentation(spec.instructions, schemas, strict=strict))
        if self.catalog:
            sections.append('## 当前可加载 Skill 目录\n' + '\n'.join(f'- {name}：{description}' for name, description in self.catalog))
        return '\n\n'.join(sections)


class ToolAdapter:
    """One Agent session's function registry, plugin index and call router.

    common/plugin.json and common/*/plugin.json entries load immediately.
    Common tools may omit skill. Other plugin manifests are
    indexed without importing their Python modules or reading Skill contents.
    Pass get_tools() to the model adapter's bind_tools() for schema generation.
    """

    # 没有显式宿主绑定的旧 Worker 沿用原有工具目录。
    sandbox_tools: SandboxTools | None = None

    # 校验并发度和插件目录，加载 common 工具并索引可选插件。
    def __init__(
        self,
        skills_directory: str | Path | None = None,
        *,
        max_workers: int = configuration.PLUGIN_TOOL_WORKERS,
        search_session: object | None = None,
        browser_navigation_scope: dict[str, Any] | None = None,
        sandbox_broker=None,
        runtime_services=None,
        execution_max_active: int = configuration.EXECUTION_MAX_ACTIVE,
        sandbox_skill_tools: Mapping[str, Sequence[Callable[..., Any]]] | None = None,
    ) -> None:
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self.skills_directory = DEFAULT_SKILLS_DIRECTORY if skills_directory is None else Path(skills_directory).resolve()
        if skills_directory is not None and not self.skills_directory.is_dir():
            raise FileNotFoundError(self.skills_directory)
        self.max_workers = max_workers
        self.sandbox_broker = sandbox_broker
        self.runtime_services = runtime_services
        self._sandbox_skill_tools = {
            key: tuple(value) for key, value in (sandbox_skill_tools or {}).items()
        }
        if self._sandbox_skill_tools and sandbox_broker is None and runtime_services is None:
            raise ValueError('Sandbox Skill services require a sandbox broker')
        self.execution_max_active = execution_max_active
        self.execution_client = None
        self.closed = False
        self._cancel_event = Event()
        self._cleanup = ExitStack()
        self._interruptors: set[Callable[[], None]] = set()
        self.context_directory: Path | None = None
        self.context_facts: Callable[[], dict[str, object]] | None = None
        self.image_inputs_enabled = False
        self.search_session = search_session
        self.browser_navigation_scope = deepcopy(browser_navigation_scope)
        self._lock = RLock()
        self.registry = ToolRegistry()
        self._remote_allowed: frozenset[str] | None = None
        self._remote_transforms: tuple[Callable, ...] = ()
        self._disabled_tools: frozenset[str] = frozenset()
        self._plugins: dict[str, _BoundPlugin] = {}
        self._plugin_enabled: dict[str, bool] = {}
        self._legacy_enabled: dict[str, bool] = {}
        self._inflight_tools: dict[str, int] = {}
        self._skills: dict[str, _Plugin] = {}
        self._contributed_skills = {}
        self._skill_disposers = {}
        self._active_skills: set[str] = set()
        self._loaded_skills: dict[str, SkillSpec] = {}
        self.extensions = ToolExtensions()

        common = sorted((self.skills_directory / "common").glob("*/plugin.json"))
        common_manifest = self.skills_directory / "common" / "plugin.json"
        if common_manifest.is_file():
            common.insert(0, common_manifest)
        optional = sorted(
            path for path in self.skills_directory.glob("*/plugin.json")
            if path.parent.name != "common"
        )
        if sandbox_broker is not None or runtime_services is not None:
            # Index optional documentation, but never import its host registry.
            # Tool activation uses only services explicitly supplied by the host.
            common = [common_manifest] if common_manifest.is_file() else []
        seen: set[str] = set()
        common_plugins: list[_Plugin] = []
        for paths, is_common in ((common, True), (optional, False)):
            for path in paths:
                documents = plugin_documents(path) if is_common else [None]
                for document in documents:
                    plugin = self._read_plugin(path, is_common=is_common, document=document)
                    if plugin.id in seen:
                        raise ValueError(f"Duplicate plugin ID: {plugin.id}")
                    seen.add(plugin.id)
                    if is_common:
                        common_plugins.append(plugin)
                    else:
                        self._skills[plugin.id] = plugin
                        if plugin.manifest is not None:
                            self.register_plugin(plugin.manifest, (), skill_ids=(plugin.id,))
        for skill_id, functions in self._sandbox_skill_tools.items():
            plugin = self._get_skill(skill_id)
            specs = tuple(tool_spec(f, plugin_id=skill_id) for f in functions)
            if not specs or tuple(spec.name for spec in specs) != plugin.function_names:
                raise ValueError('Sandbox Skill services must match the declared synchronous tool functions')
            self._sandbox_skill_tools[skill_id] = specs
        for plugin in common_plugins:
            self._load_and_register(plugin)

    @classmethod
    def from_functions(cls, functions: Sequence[Callable[..., Any]], *, max_workers: int = configuration.EXPLICIT_TOOL_WORKERS) -> "ToolAdapter":
        """只注册可信调用方明确提供的函数，不发现或导入任何宿主插件。"""
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        functions = list(functions)
        if any(not inspect.isfunction(f) or inspect.iscoroutinefunction(f) for f in functions):
            raise TypeError("工具入口必须是同步函数")
        adapter = cls.__new__(cls)
        adapter.skills_directory = None
        adapter.max_workers = max_workers
        adapter.sandbox_broker = None
        adapter.runtime_services = None
        adapter._sandbox_skill_tools = {}
        adapter.execution_max_active = configuration.EXECUTION_MAX_ACTIVE
        adapter.execution_client = None
        adapter.closed = False
        adapter._cancel_event = Event()
        adapter._cleanup = ExitStack()
        adapter._interruptors = set()
        adapter.context_directory = None
        adapter.context_facts = None
        adapter.image_inputs_enabled = False
        adapter.search_session = None
        adapter.browser_navigation_scope = None
        adapter._lock = RLock()
        adapter.registry = ToolRegistry()
        adapter._remote_allowed = None
        adapter._remote_transforms = ()
        adapter._disabled_tools = frozenset()
        adapter._plugins = {}
        adapter._plugin_enabled = {}
        adapter._legacy_enabled = {}
        adapter._inflight_tools = {}
        adapter._skills = {}
        adapter._contributed_skills = {}
        adapter._skill_disposers = {}
        adapter._active_skills = set()
        adapter._loaded_skills = {}
        adapter.extensions = ToolExtensions()
        adapter._register_many(functions)
        return adapter

    @property
    def active_skill_ids(self) -> frozenset[str]:
        '''返回当前仍启用的已加载 Skill，供检查点恢复。例如 adapter.active_skill_ids。'''
        with self._lock:
            return frozenset(skill for skill in self._active_skills if self._skill_enabled(skill))

    def request_cancel(self):
        """Immediately prevent new tool dispatch without waiting for process cleanup."""
        with self._lock:
            self.closed = True
            self._cancel_event.set()
        self.interrupt_calls()

    def interrupt_calls(self) -> None:
        '''通知支持中断的服务取消在途调用。示例：Worker 停止当前回合时调用。'''
        with self._lock:
            callbacks = tuple(self._interruptors)
        for callback in callbacks:
            callback()

    def close(self):
        """Host task-cancellation hook. Do not call at each model turn."""
        self.request_cancel()
        with self._lock:
            client = self.execution_client
            cleanup = self._cleanup.pop_all()
        with cleanup:
            return client.close() if client is not None else None

    def add_cleanup(
        self, callback: Callable[[], None], *, interrupt: Callable[[], None] | None = None,
    ) -> None:
        '''登记适配器资源与可选中断入口。示例：adapter.add_cleanup(close, interrupt=cancel)。'''
        with self._lock:
            if self.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            self._cleanup.callback(callback)
            if interrupt is not None:
                self._interruptors.add(interrupt)
                self._cleanup.callback(self._interruptors.discard, interrupt)

    def bind_sandbox(
        self, session: SandboxSession,
    ) -> SandboxTools:
        '''为当前适配器发布获准的本机工具。示例：adapter.bind_sandbox(manager.open_session(binding))。

        重新绑定须先确认旧会话关闭。
        '''
        return self._install_sandbox(session, close_session=True)

    def attach_sandbox(self, manager: SandboxManager, *, auth: str) -> SandboxTools:
        '''挂载宿主管理的一代工具。例如 adapter.attach_sandbox(manager, auth=session.session_id)。

        宿主自行暂停、重绑和关闭会话。关闭适配器会解除工具挂载。
        '''
        return self._install_sandbox(manager.session(auth), close_session=False)

    def _install_sandbox(self, session: SandboxSession, *, close_session: bool) -> SandboxTools:
        '''原子发布绑定，例如新接入口和兼容入口共用此过程，保留各自的清理责任。'''
        from ..sandbox_tools import SandboxTools

        with self._lock:
            if self.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            # 公共截图工具从适配器取读取端口，完成本次读取前不得交换端口。
            if any(
                self._inflight_tools.get(spec.name) and getattr(spec.function, 'uses_binding_reader', False)
                for spec in self.registry.specs()
            ):
                raise ValueError('PLUGIN_BUSY: 请在截图读取完成后更换沙箱绑定。')
            if self.sandbox_tools is not None:
                if not self.sandbox_tools.session.closed:
                    raise ValueError('SANDBOX_ALREADY_BOUND')
                self.sandbox_tools.close()
            bound = SandboxTools(session, close_session=close_session)
            bound.install(
                self, DEFAULT_SKILLS_DIRECTORY / 'sandbox',
                allowed=self._remote_allowed, transforms=self._remote_transforms,
            )
            self.sandbox_tools = bound
            # 同一适配器可在用户暂停后换代。只注册一份当前绑定的回调，避免持有所有旧会话。
            if self._interrupt_sandbox not in self._interruptors:
                self.add_cleanup(self._close_sandbox, interrupt=self._interrupt_sandbox)
            return bound

    def _interrupt_sandbox(self) -> None:
        '''通知当前绑定解除前台等待。例如当前 Agent 取消模型回合时调用。'''
        if self.sandbox_tools is not None:
            self.sandbox_tools.interrupt()

    def _close_sandbox(self) -> None:
        '''释放最后发布的沙箱工具与资源。例如 adapter.close() 会触发此回调。'''
        if self.sandbox_tools is not None:
            self.sandbox_tools.close()

    def release_skill_tools(self, bindings):
        """Revoke only the supplied host bindings and their activated functions."""
        with self._lock:
            for identifier, specs in bindings.items():
                if self._sandbox_skill_tools.get(identifier) == tuple(specs):
                    self._sandbox_skill_tools.pop(identifier)
                    self._active_skills.discard(identifier)
                    self._loaded_skills.pop(identifier, None)
                    remove = self._skill_disposers.pop(identifier, None)
                    if remove:
                        remove()

    # 校验清单字段、导出函数名和插件内部文件路径。
    @staticmethod
    def _read_plugin(path: Path, *, is_common: bool = False, document: dict | None = None) -> _Plugin:
        '''读取且校验目录元数据；示例：ToolAdapter._read_plugin(path, is_common=True)。'''
        data = document if document is not None else json.loads(path.read_text(encoding="utf-8"))
        fields = ("id",)
        if not is_common:
            fields += ("skill",)
        if not isinstance(data, dict) or any(
            not isinstance(data.get(field), str) or not data[field].strip()
            for field in fields
        ):
            raise ValueError(f"Plugin manifest requires non-empty string fields {fields}: {path}")
        validate_plugin_metadata(data['id'], data.get('name'), data.get('description'))
        if "skill" in data and (not isinstance(data["skill"], str) or not data["skill"].strip()):
            raise ValueError(f"Plugin skill must be a non-empty string when provided: {path}")
        names = data.get("function_name", [])
        if isinstance(names, str):
            names = [names]
        if (not isinstance(names, list) or (is_common and not names)
                or any(not isinstance(name, str) or not name.isidentifier() for name in names)
                or len(names) != len(set(names))):
            raise ValueError(f"function_name requires a name or, for common, distinct names: {path}")
        if names and (not isinstance(data.get('registry_path'), str) or not data['registry_path'].strip()):
            raise ValueError('Tool plugin requires registry_path')
        if not is_common and " ".join(data["id"].split()).casefold() == "list all":
            raise ValueError('Plugin ID "list all" is reserved for Skill listing')

        # 将清单路径限定在插件根目录内，并要求目标文件存在。
        def relative_file(value: str) -> Path:
            root = path.parent.resolve()
            result = (root / value).resolve()
            if Path(value).is_absolute() or not result.is_relative_to(root):
                raise ValueError(f"Plugin path must be relative to its root: {value}")
            if not result.is_file():
                raise FileNotFoundError(result)
            return result

        instructions = data.get('tool_instructions', {})
        dependencies = data.get('tool_dependencies', {})
        if (not isinstance(instructions, dict) or not isinstance(dependencies, dict)
                or set(instructions) - set(names) or set(dependencies) - set(names)
                or any(not isinstance(value, str) or not value.strip() for value in instructions.values())
                or any(not isinstance(value, list) or any(not isinstance(name, str) or not name for name in value)
                       for value in dependencies.values())):
            raise ValueError('INVALID_TOOL_DOCUMENTATION')
        if not is_common and instructions:
            raise ValueError('SKILL_DOCUMENTATION_MUST_BE_IN_SKILL')
        hook = data.get('before_disable', '')
        if not isinstance(hook, str) or hook and not hook.isidentifier():
            raise ValueError('INVALID_PLUGIN_DISABLE_HOOK')
        manifest = None
        if is_common or not names:
            manifest = (manifest_from_document(data) if 'tool_metadata' in data else
                        ToolPluginManifest(data['id'], data['name'], data['description'],
                                           version=data.get('version', '1'),
                                           skills=() if is_common else (data['id'],)))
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

    # 隔离导入插件、绑定会话并注册选定函数；失败时撤销导入缓存。
    def _load_and_register(self, plugin: _Plugin, *, skill_content: str | None = None) -> Callable[[], None]:
        # Revalidate the path before importing: a symlink could have changed
        # since the manifest was indexed.
        self._validate_plugin_file(plugin, plugin.registry_path)
        module_name = f"_agent_tool_{uuid4().hex}"
        spec = importlib.util.spec_from_file_location(
            module_name, plugin.registry_path,
            submodule_search_locations=[str(plugin.registry_path.parent)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load tool entry: {plugin.registry_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            bind = getattr(module, "bind_tool_adapter", None)
            if bind is not None:
                if not inspect.isfunction(bind) or inspect.iscoroutinefunction(bind):
                    raise TypeError("bind_tool_adapter must be a synchronous Python function")
                bind(self)
            functions = []
            for name in plugin.function_names:
                function = getattr(module, name)
                if not inspect.isfunction(function) or inspect.iscoroutinefunction(function):
                    raise TypeError(f"Tool entry must be a synchronous Python function: {name}")
                functions.append(function)
            instructions = {name: self._validate_plugin_file(plugin, path).read_text(encoding='utf-8')
                            for name, path in plugin.instructions}
            dependencies = dict(plugin.dependencies)
            specs = tuple(replace(tool_spec(function, plugin_id=plugin.id),
                                  instructions=instructions.get(function.__name__, ''),
                                  requires_tools=dependencies.get(function.__name__, ())) for function in functions)
            if skill_content is not None:
                self._validate_skill_content(skill_content, specs)
            if plugin.manifest is not None:
                hook = getattr(module, plugin.before_disable) if plugin.before_disable else None
                return self.register_plugin(plugin.manifest, specs, before_disable=hook)
            return self._register_many(specs)
        except Exception:
            for name in list(sys.modules):
                if name == module_name or name.startswith(module_name + "."):
                    sys.modules.pop(name, None)
            raise

    # 将单个函数交给批量注册流程，复用重名检查。
    def _register(self, function: Callable[..., Any]) -> None:
        self._register_many([function])

    # 持锁检查整批函数名，全部通过后再更新注册表。
    def _register_many(self, functions):
        with self._lock:
            if self.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            specs = tuple(tool_spec(function) for function in functions)
            # Extension conflicts also reject the entire registration transaction.
            self.extensions.tools([spec.function for spec in (*self.registry.specs(), *specs)])
            return self.registry.register(specs)

    def register_tools(self, functions):
        """Atomically register functions/ToolSpecs; return their exact disposer."""
        return self._register_many(functions)

    def replace_tool_set(self, old: Sequence[ToolSpec], new: Sequence[ToolSpec]) -> None:
        '''在快照之间原子更新一组会话工具。示例：adapter.replace_tool_set(previous, selected)。'''
        with self._lock:
            if self.closed and new:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            if self._remote_allowed is not None:
                new = tuple(spec for spec in new if spec.name in self._remote_allowed)
            for function in self.extensions.tools([spec.function for spec in new]):
                tool_spec(function).model_schema()
            self.registry.replace_owned(old, new, self._remote_transforms)

    def register_plugin(
        self, manifest: ToolPluginManifest, tools: Sequence[ToolSpec | Callable],
        *, before_disable: Callable[[], None] | None = None,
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
        if (set(actual) != set(names) or len(actual) != len(set(actual)) or before_disable is not None and
                (not callable(before_disable) or inspect.iscoroutinefunction(before_disable))):
            raise ValueError('INVALID_TOOL_PLUGIN_CONTRIBUTION: ' + manifest.id)
        with self._lock:
            if manifest.id in self._plugins:
                raise ValueError('DUPLICATE_TOOL_PLUGIN: ' + manifest.id)
            occupied = {name for row in self._plugins.values() for name in row.names}
            if occupied.intersection(names):
                raise ValueError('Duplicate tool name: ' + ', '.join(sorted(occupied.intersection(names))))
            registration = _BoundPlugin(manifest, names, tuple(spec.name for spec in specs),
                                        before_disable, tuple(skill_ids))
            self._plugins[manifest.id] = registration
            try:
                disabled = self._selection(self._plugin_enabled, self._legacy_enabled)
                remove = self._register_many(specs)
            except BaseException:
                self._plugins.pop(manifest.id)
                raise
            self._disabled_tools = disabled

        def dispose() -> None:
            '''原子撤销本次插件；示例：插件资源关闭时调用，不影响后来的同名注册。'''
            with self._lock:
                if self._plugins.get(manifest.id) is registration:
                    if not self.closed:
                        self._check_removal(set(registration.names), plugin_ids={manifest.id})
                    remove()
                    self._plugins.pop(manifest.id)
                    self._disabled_tools = self._selection(self._plugin_enabled, self._legacy_enabled)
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

    def _check_removal(self, removed: set[str], *, plugin_ids: set[str] | None = None) -> None:
        '''撤销前检查在途调用和插件资源；示例：配置事务在同一锁内检查并发布。'''
        if any(self._inflight_tools.get(name, 0) for name in removed):
            raise ValueError('PLUGIN_BUSY: 工具仍在执行，请等待完成后再关闭插件。')
        for row in self._plugins.values():
            selected = bool(removed.intersection(row.names)) or row.manifest.id in (plugin_ids or set())
            if selected and row.before_disable is not None:
                row.before_disable()

    def configure_plugins(
        self, enabled: Mapping[str, bool], *, legacy_tools: Mapping[str, bool] | None = None,
    ) -> None:
        '''事务性启停插件；示例：configure_plugins({'builtin.shell': False})。

        旧逐工具配置只用于迁移；半组选择拒绝发布。检查失败或 Skill 激活失败保持原选择。
        '''
        legacy = dict(legacy_tools or {})
        with self._lock:
            disabled = self._selection(enabled, legacy)
            self._check_removal(set(disabled - self._disabled_tools), plugin_ids={
                identifier for identifier in self._plugins
                if enabled.get(identifier) is False and self._plugin_enabled.get(identifier) is not False
            })
            previous = self._disabled_tools
            previous_plugins = self._plugin_enabled
            self._plugin_enabled = dict(enabled)
            active = set(self._active_skills)
            self._disabled_tools = disabled
            try:
                loaders = [spec for spec in self.registry.specs()
                           if getattr(spec.function, 'loads_skills', False)]
                if loaders and all(spec.name in disabled for spec in loaders):
                    for entry in self.get_skill_descriptions():
                        self.on_skill_read(entry['id'])
                self.snapshot()
            except BaseException:
                self._disabled_tools = previous
                self._plugin_enabled = previous_plugins
                for identifier in set(self._active_skills) - active:
                    self._skill_disposers.pop(identifier)()
                    self._loaded_skills.pop(identifier, None)
                    self._active_skills.discard(identifier)
                raise
            self._legacy_enabled = legacy

    def bind_skill_tools(self, bindings: Mapping[str, Sequence[ToolSpec]]) -> None:
        '''绑定新启用插件的授权入口；示例：adapter.bind_skill_tools({'search': specs})。'''
        with self._lock:
            pending = {}
            for identifier, values in bindings.items():
                plugin = self._get_skill(identifier)
                specs = tuple(tool_spec(value) for value in values)
                if tuple(spec.name for spec in specs) != plugin.function_names:
                    raise ValueError('SKILL_TOOL_CATALOG_MISMATCH: ' + identifier)
                existing = self._sandbox_skill_tools.get(identifier)
                if existing is not None and existing != specs:
                    raise ValueError('SKILL_TOOL_BINDING_CONFLICT: ' + identifier)
                pending[identifier] = specs
            self._sandbox_skill_tools.update(pending)

    def configure_tools(self, enabled: Mapping[str, bool]) -> None:
        '''兼容旧宿主，仍拒绝半组插件；示例：configure_tools({'apply_patch': False})。'''
        self.configure_plugins({}, legacy_tools=enabled)

    def register_skills(self, skills):
        """Install package-owned instructions without importing workspace code."""
        with self._lock:
            if self.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            pending = {}
            for skill in skills:
                if not isinstance(skill, SkillSpec):
                    raise TypeError('INVALID_PLUGIN_SKILL')
                if skill.id in self._skills or skill.id in self._contributed_skills or skill.id in pending:
                    raise ValueError('Duplicate plugin ID: ' + skill.id)
                pending[skill.id] = skill
            self._contributed_skills.update(pending)

        def dispose():
            with self._lock:
                for identifier, skill in pending.items():
                    if self._contributed_skills.get(identifier) is skill:
                        self._contributed_skills.pop(identifier)
                        self._active_skills.discard(identifier)
                        self._loaded_skills.pop(identifier, None)
                        remove_tools = self._skill_disposers.pop(identifier, None)
                        if remove_tools:
                            remove_tools()
        return dispose

    def restrict_tools(self, allowed, *, transform=None) -> None:
        """Restrict an unshared adapter before publishing it to a reviewer."""
        with self._lock:
            allowed = set(allowed)
            current = {spec.name for spec in self.registry.specs()}
            for row in self._plugins.values():
                members = set(row.eager_names) & current
                if members & allowed and members - allowed:
                    raise ValueError('PLUGIN_SELECTION_INCOMPLETE: ' + row.manifest.id)
            self._check_removal(current - allowed)
            self.registry.restrict(allowed, transform)
            # 会话已收紧时，后续刷新仍遵循同一允许集合及宿主包装顺序。
            permitted = frozenset(allowed)
            self._remote_allowed = (
                permitted if self._remote_allowed is None else self._remote_allowed & permitted
            )
            if transform is not None:
                self._remote_transforms += (transform,)

    def get_tools(self) -> list[Callable[..., Any]]:
        '''返回本次真实可用的函数。例如实际派发前再次核对旧请求是否已被撤权。'''
        with self._lock:
            facts = self.sandbox_tools.description() if self.sandbox_tools is not None else None
            return self._tools_for(facts)

    def _tools_for(self, facts: dict[str, object] | None) -> list[Callable[..., Any]]:
        '''使用同一份能力事实筛选目录。例如 snapshot 同步构建模型说明和函数清单。'''
        functions = [
            spec.function for spec in self.registry.specs() if spec.name not in self._disabled_tools
            and (facts is None or self.sandbox_tools.allowed(spec.name, facts))
        ]
        policy = getattr(self, 'execution_policy', None)
        if policy is not None and getattr(policy, 'id', None) not in self.extensions:
            functions = policy.tools(functions)
        return self.extensions.tools(functions)

    def snapshot(self) -> ToolSnapshot:
        '''生成一次模型请求与原调用批次共同使用的快照。例如 adapter.snapshot().instructions()。'''
        with self._lock:
            facts = self.sandbox_tools.description() if self.sandbox_tools is not None else None
            functions = self._tools_for(facts) if facts is not None else self.get_tools()
            specs = {spec.name: spec for spec in self.registry.specs()}
            for row in self._plugins.values():
                members = set(row.eager_names)
                if members & specs.keys() and members - specs.keys():
                    raise ValueError('PLUGIN_REGISTRATION_INCOMPLETE: ' + row.manifest.id)
            snapshot = ToolSnapshot(self, tuple(
                specs[function.__name__].with_function(function) if function.__name__ in specs
                else tool_spec(function) for function in functions),
                tuple(skill for skill in self._loaded_skills.values() if self._skill_enabled(skill.id)),
                tuple((item['id'], item['description']) for item in self.get_skill_descriptions()))
            if facts is not None:
                visible = {spec.name for spec in snapshot.specs}
                snapshot = replace(
                    snapshot, binding=self.sandbox_tools,
                    environment=self.sandbox_tools.model_description(facts, visible),
                )
            snapshot.instructions()
            return snapshot

    def get_skill_descriptions(self) -> list[dict[str, str]]:
        """Provide manifest descriptions to load_prompt without loading Skills."""
        entries = [
            {"id": plugin.id, "description": plugin.description}
            for plugin in self._skills.values()
            if not plugin.function_names or not (self.sandbox_broker is not None or self.runtime_services is not None)
            or plugin.id in self._sandbox_skill_tools
        ] + [{'id': skill.id, 'description': skill.description} for skill in self._contributed_skills.values()]
        return [entry for entry in entries if self._skill_enabled(entry['id'])]

    def _skill_enabled(self, skill_id: str) -> bool:
        '''按工具选择检查整个 Skill 激活单元；示例：关闭 search 后隐藏其目录和正文。'''
        plugin = self._get_skill(skill_id)
        if any(skill_id in row.skill_ids and self._plugin_enabled.get(row.manifest.id) is False
               for row in self._plugins.values()):
            return False
        names = (tuple(tool_spec(tool).name for tool in plugin.tools)
                 if isinstance(plugin, SkillSpec) else plugin.function_names)
        disabled = set(names).intersection(self._disabled_tools)
        if disabled and len(disabled) != len(names):
            raise ValueError('SKILL_TOOL_SELECTION_INCOMPLETE: ' + skill_id)
        return not disabled

    # 按精确插件 ID 查询索引；未知 ID 给出可发现的错误。
    def _get_skill(self, skill_id: str) -> _Plugin:
        if not isinstance(skill_id, str) or skill_id not in self._skills and skill_id not in self._contributed_skills:
            raise ValueError(f'Unknown Skill ID: {skill_id!r}. Use skill("list all") to list available IDs.')
        return self._contributed_skills.get(skill_id) or self._skills[skill_id]

    # 重新解析真实路径，防止索引后文件被移除或链接指向根目录之外。
    @staticmethod
    def _validate_plugin_file(plugin: _Plugin, path: Path) -> Path:
        resolved = path.resolve()
        if not resolved.is_relative_to(plugin.root):
            raise ValueError(f"Plugin file is outside its root: {path}")
        if not resolved.is_file():
            raise FileNotFoundError(path)
        return resolved

    def get_skill_path(self, skill_id: str) -> Path:
        """Host-only indexed path lookup; does not read or activate a Skill."""
        plugin = self._get_skill(skill_id)
        if isinstance(plugin, SkillSpec):
            raise ValueError('Installed plugin Skill is supplied as content, not a host path')
        if plugin.skill is None:
            raise ValueError(f"Plugin has no Skill file: {skill_id}")
        return self._validate_plugin_file(plugin, plugin.skill)

    def read_skill(self, skill_id: str) -> str:
        '''激活获准的配套工具并返回完整正文。例如 read_skill('报价') 返回本次调用的文本结果。'''
        try:
            with self._lock:
                previous = self._loaded_skills.get(skill_id)
                self.on_skill_read(skill_id)
                try:
                    # 激活后再取实际可见的工具，正文可以引用刚注册的配套工具。
                    schemas = {
                        spec.name: spec.model_schema()['function']['parameters']
                        for spec in self.snapshot().specs
                    }
                    return render_documentation(
                        self._loaded_skills[skill_id].content, schemas, strict=strict_tool_examples.get(),
                    )
                except BaseException:
                    # 示例无法按当前权限或协议交付时，撤销此次读取产生的状态变化。
                    if previous is None:
                        self._skill_disposers.pop(skill_id)()
                        self._active_skills.remove(skill_id)
                        del self._loaded_skills[skill_id]
                    else:
                        self._loaded_skills[skill_id] = previous
                    raise
        except LogWriteError:
            raise
        except Exception as exc:
            record("skill.activation_failed", component="tool", level="ERROR", reason="读取或激活 Skill 失败", exception=exc, skill_id=skill_id)
            if (self.sandbox_broker is not None or self.runtime_services is not None):
                raise ValueError('SKILL_UNAVAILABLE: cannot read or activate this Skill') from None
            raise

    def _validate_skill_content(self, content: str, specs: tuple[ToolSpec, ...]) -> None:
        '''发布前校验整个 Skill 的示例；示例：adapter._validate_skill_content(content, tools)。'''
        functions = self.extensions.tools([spec.function for spec in (*self.registry.specs(), *specs)])
        from .schema import function_to_tool
        schemas = {function.__name__: function_to_tool(function)['function']['parameters'] for function in functions}
        render_documentation(content, schemas)
        for spec in specs:
            if set(spec.requires_tools) - schemas.keys():
                raise ValueError('TOOL_DEPENDENCY_MISSING: ' + spec.name)

    def on_skill_read(self, skill_id: str) -> None:
        """Activate a successfully read Skill once in this adapter session."""
        with self._lock:
            plugin = self._get_skill(skill_id)
            if not self._skill_enabled(skill_id):
                raise ValueError('SKILL_DISABLED: ' + skill_id)
            content = plugin.content if isinstance(plugin, SkillSpec) else self.get_skill_path(skill_id).read_bytes().decode('utf-8')
            if not content.strip():
                raise ValueError('INVALID_PLUGIN_SKILL')
            if skill_id in self._active_skills:
                # 显式重读可更新文档，但不能重复注册或替换已发布的实现。
                self._validate_skill_content(content, ())
                self._loaded_skills[skill_id] = replace(self._loaded_skills[skill_id], content=content)
                return
            if isinstance(plugin, SkillSpec):
                specs = tuple(replace(tool_spec(tool), instructions='') for tool in plugin.tools)
                self._validate_skill_content(content, specs)
                remove = self._register_many(specs)
            elif not plugin.function_names:
                specs = ()
                self._validate_skill_content(content, specs)
                remove = self._register_many(specs)
            elif (self.sandbox_broker is not None or self.runtime_services is not None):
                functions = self._sandbox_skill_tools.get(skill_id)
                if functions is None:
                    record("integration.not_bound", component="tool", level="WARNING",
                           reason="宿主未绑定此 Skill 的授权工具服务，已拒绝激活", skill_id=skill_id)
                    raise ValueError('SKILL_TOOL_SERVICE_UNAVAILABLE: ' + skill_id)
                specs = tuple(replace(tool_spec(tool), instructions='') for tool in functions)
                self._validate_skill_content(content, specs)
                remove = self._register_many(specs)
            else:
                remove = self._load_and_register(plugin, skill_content=content)
                specs = tuple(spec for spec in self.registry.specs() if spec.name in plugin.function_names)
            self._skill_disposers[skill_id] = remove
            self._loaded_skills[skill_id] = SkillSpec(skill_id, plugin.description, content, specs)
            self._active_skills.add(skill_id)

    def execute_tool_calls(
        self,
        tool_calls: Sequence[ToolCall],
        *,
        parallel: bool | None = None,
        snapshot: ToolSnapshot | None = None,
    ) -> list[ToolMessage]:
        """Route a batch and return messages in original call order.

        None automatically overlaps consecutive explicitly parallel-safe tools;
        all other tools are barriers. Explicit True is for caller-verified
        independent calls; False serializes everything. Each tool controls its
        timeout, and no calls are automatically retried.
        """
        calls = list(tool_calls)
        ids: set[str] = set()
        for call in calls:
            if not isinstance(call, ToolCall) or not isinstance(call.id, str) or not call.id.strip():
                raise ValueError("Each tool call must have a non-empty ID")
            if call.id in ids:
                raise ValueError(f"Duplicate tool call ID: {call.id}")
            ids.add(call.id)
        # Copy each call separately so reused argument objects cannot be shared
        # between executions through deepcopy's batch-wide memo.
        calls = [deepcopy(call) for call in calls]
        # 批次开始时固定工具快照；本批读取 Skill 激活的工具从下一批才能调用。
        snapshot = snapshot if snapshot is not None else self.snapshot()
        if snapshot.owner is not self:
            raise ValueError('TOOL_SNAPSHOT_OWNER_MISMATCH')
        functions = {function.__name__: function for function in snapshot.functions}
        schemas = snapshot.schemas()
        require_purpose = 'presentation.purpose' in self.extensions
        # 批次准备也可能读取文件版本，仅把通过业务校验的调用交给后端。
        failures = {
            call.id: validate_call(call, schemas.get(call.name), require_purpose=require_purpose)
            for call in calls if isinstance(call.name, str)
        }
        batch_scope = None
        available: set[str] = set()
        with self._lock:
            if not self.closed and snapshot.binding is not None and snapshot.binding is self.sandbox_tools:
                available = {
                    f.__name__ for f in self.get_tools() if functions.get(f.__name__) is f
                }
        if snapshot.binding is not None and available:
            # 持有原代快照，文件版本读取在目录锁外执行；撤权仍由沙箱准入核对。
            admitted = [call for call in calls if call.id in failures and failures[call.id] is None]
            batch_scope = snapshot.binding.prepare_batch(admitted, available)
        has_barrier = any(
            getattr(functions.get(call.name), "scheduling_barrier", False)
            for call in calls if isinstance(call.name, str)
        )
        def dispatch(call, registry):
            # Every batch, including ordinary sequential and queued parallel calls,
            # must observe cancellation before invoking another tool.
            if self.closed:
                return ToolMessage(tool_call_id=call.id, content={
                    "success": False, "status": "cancelled", "error": {"code": "TASK_CANCELLED"},
                })
            if not isinstance(call.name, str):
                return ToolMessage(call.id, {'success': False, 'error': {
                    'code': 'INVALID_ARGUMENT', 'message': 'Tool name must be a string'}})
            # 宿主直接调用与模型调用共用校验逻辑，启用用途扩展时要求填写 purpose。
            if not isinstance(call.arguments, dict) and 'presentation.purpose' not in self.extensions:
                return ToolMessage(call.id, '工具格式错误')
            # Unregistration/restriction may revoke an admitted tool, but newly
            # registered tools never expand an already-issued request snapshot.
            current = {function.__name__: function for function in self.get_tools()}
            failure = failures[call.id]
            if current.get(call.name) is not registry.get(call.name):
                failure = validate_call(call, None, require_purpose=require_purpose)
            if failure is not None:
                record('tool.rejected', component='tool', level='ERROR', reason=failure['error']['message'],
                       stage='schema_validation', tool_call_id=call.id, name=call.name,
                       code=failure['error']['code'], issues=failure['error']['issues'])
                return self.extensions.rejected(call, registry, ToolMessage(call.id, failure))
            # 准入与停用共用锁；检查资源空闲后不能再插入一个尚未记账的新调用。
            with self._lock:
                current = {function.__name__: function for function in self.get_tools()}
                changed_reader = (
                    snapshot.binding is not self.sandbox_tools
                    and getattr(registry.get(call.name), 'uses_binding_reader', False)
                )
                if self.closed or changed_reader or current.get(call.name) is not registry.get(call.name):
                    return ToolMessage(call.id, {'success': False, 'error': {
                        'code': 'TOOL_REVOKED', 'message': '此工具已撤销，调用未执行。'}})
                # 先持有批次作用域再放开准入锁，关闭时可等到最后一个调用释放挂载。
                scope = ExitStack()
                if batch_scope is not None:
                    scope.enter_context(batch_scope(call))
                self._inflight_tools[call.name] = self._inflight_tools.get(call.name, 0) + 1
            try:
                execute = self._execute_call
                policy = getattr(self, 'execution_policy', None)
                if policy is not None and getattr(policy, 'id', None) not in self.extensions:
                    execute = lambda current, selected: policy.dispatch(current, selected, self._execute_call, cancelled=self.closed)
                with scope:
                    return self.extensions.dispatch(call, registry, execute, cancelled=self.closed)
            finally:
                with self._lock:
                    self._inflight_tools[call.name] -= 1

        if parallel is None or (parallel is True and has_barrier):
            # Opt-in function metadata: consecutive safe calls overlap; every
            # other tool is a barrier. The function snapshot remains batch-local.
            results = []
            block = []

            def flush():
                if not block:
                    return
                with ThreadPoolExecutor(max_workers=self.max_workers) as workers, ThreadPoolExecutor(max_workers=configuration.CONTROL_TOOL_WORKERS) as controls:
                    futures = []
                    for call in block:
                        function = functions.get(call.name)
                        operation = call.arguments.get("operation") if isinstance(call.arguments, dict) else None
                        control = (getattr(function, 'control_tool', False) or
                                   isinstance(operation, str) and operation in getattr(function, "control_operations", ()))
                        pool = controls if control else workers
                        futures.append(pool.submit(copy_context().run, dispatch, call, functions))
                    results.extend(future.result() for future in futures)
                block.clear()

            for call in calls:
                function = functions.get(call.name) if isinstance(call.name, str) else None
                if (parallel is True or getattr(function, "parallel_safe", False)) and not getattr(function, "scheduling_barrier", False):
                    block.append(call)
                else:
                    flush()
                    results.append(dispatch(call, functions))
            flush()
            return results
        if not parallel or len(calls) < 2:
            return [dispatch(call, functions) for call in calls]
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            # Each future receives its own ToolCall. The completion position
            # never determines the ID attached to a result.
            futures = [executor.submit(copy_context().run, dispatch, call, functions) for call in calls]
            return [future.result() for future in futures]

    # 校验参数并执行单个工具，将异常转换为保留调用 ID 的结果。
    @staticmethod
    @observed("tool", "tool.dispatch")
    def _execute_call(
        call: ToolCall,
        functions: dict[str, Callable[..., Any]],
    ) -> ToolMessage:
        record("tool.input", component="tool", reason="记录工具调用与诊断参数",
               tool_call_id=call.id, name=call.name, arguments=diagnostic_arguments(call))
        # 为当前工具调用构造带原始 ID 的结构化失败结果。
        def failure(code: str, message: str) -> ToolMessage:
            record("tool.rejected", component="tool", level="ERROR", reason=message,
                   code=code, tool_call_id=call.id, name=call.name)
            return ToolMessage(tool_call_id=call.id, content={
                "success": False, "error": {"code": code, "message": message},
            })

        if not isinstance(call.arguments, dict):
            record("tool.invalid_arguments", component="tool", level="ERROR", reason="工具参数不是 JSON 对象，调用未执行",
                   tool_call_id=call.id, name=call.name, arguments=diagnostic_arguments(call))
            return ToolMessage(tool_call_id=call.id, content="工具格式错误")
        if not isinstance(call.name, str):
            return failure("INVALID_ARGUMENT", "Tool name must be a string")
        function = functions.get(call.name)
        if function is None:
            return failure("UNKNOWN_TOOL", f"Unknown tool: {call.name}")
        try:
            # Snapshot a mutable return value before a later call changes it.
            arguments = call.arguments
            if operation_schemas(function):
                arguments = internal_arguments(arguments)
                # Explicit wrapper parameters remain outside the internal payload.
                for name in inspect.signature(function).parameters:
                    if name not in {'operation', 'arguments'} and name in arguments['arguments']:
                        arguments[name] = arguments['arguments'].pop(name)
            content = deepcopy(function(**arguments))
        except LogWriteError:
            raise
        except TimeoutError as error:
            record("tool.exception", component="tool", level="ERROR", reason="工具调用超时", exception=error, tool_call_id=call.id)
            return failure("TOOL_TIMEOUT", str(error))
        except Exception as error:
            record("tool.exception", component="tool", level="ERROR", reason="工具调用抛出异常", exception=error, tool_call_id=call.id)
            return failure("TOOL_EXECUTION_ERROR", str(error))
        # 能力来源是可信注册定义；工具输出中的同名字段不参与判断。
        capabilities = ('execution',) if getattr(function, 'execution_job', False) else ()
        return ToolMessage(tool_call_id=call.id, content=content, tool_capabilities=capabilities)
