'''发现可信工具插件，校验身份与展示元数据，并管理会话范围的插件资源。

工作空间和模型只选择已注册标识与 JSON 配置；工厂同步运行，异步操作由插件服务拥有。
'''
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from importlib.metadata import entry_points
import inspect
import json
import re
from threading import Event, RLock
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .adapter import ToolAdapter, WorkerToolState

from jsonschema import Draft7Validator

from ..plugin_metadata import validate_plugin_metadata
from .contracts import SkillSpec, ToolInfo, ToolSpec, tool_spec

API_VERSION = 1


@dataclass(frozen=True)
class ToolPluginManifest:
    '''声明工具插件元数据；示例：ToolPluginManifest('example.files', '文件', '读取授权文件。')。

    name、description 必须非空，description 最多 80 字符，由注册表统一校验。
    '''

    id: str
    name: str
    description: str
    version: str = '1'
    api_version: int = API_VERSION
    requires: tuple[str, ...] = ()
    # These plugins are recreated after user stop; other services retain state
    # until the conversation closes. Ordinary tool-adapter turnover retains both.
    restart_on_stop: bool = False
    tools: tuple[ToolInfo, ...] = ()
    # 声明所属 Skill 身份，目录据此区分普通工具插件与 Skill 插件，不启动工厂来猜测。
    skills: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolContribution:
    tools: tuple[ToolSpec | Callable, ...] = ()
    skill_tools: Mapping[str, tuple[ToolSpec | Callable, ...]] = field(default_factory=dict)
    # Optional service handle for host compatibility/inspection, never model input.
    state: object = None
    skills: tuple[SkillSpec, ...] = ()
    # 插件提供只读的停用前检查；抛错时保持当前工具与说明完整可用。
    before_disable: Callable[[], None] | None = None


@dataclass(frozen=True)
class ToolPluginRegistration:
    manifest: ToolPluginManifest
    create: Callable
    config_schema: dict = field(default_factory=lambda: {
        'type': 'object', 'properties': {}, 'additionalProperties': False})


class ToolPluginContext:
    """Only declared services are visible. Own resources before further setup."""
    def __init__(self, services):
        self.services = MappingProxyType(dict(services))
        self.cancel = Event()
        self._resources = ExitStack()
        self._cancellations = []

    def require(self, name):
        try:
            return self.services[name]
        except KeyError:
            raise ValueError('TOOL_PLUGIN_SERVICE_UNDECLARED: ' + name) from None

    def own(self, resource, *, close=None, request_cancel=None):
        """Adopt a resource for rollback and reverse-order conversation teardown."""
        close = close if close is not None else resource.close
        if not callable(close) or inspect.iscoroutinefunction(close):
            raise TypeError('Tool plugin cleanup must be synchronous')
        if request_cancel is not None and (not callable(request_cancel) or inspect.iscoroutinefunction(request_cancel)):
            raise TypeError('Tool plugin cancellation must be synchronous')
        self._resources.callback(close)
        if request_cancel is not None:
            self._cancellations.append(request_cancel)
        return resource

    def request_cancel(self):
        if self.cancel.is_set():
            return
        self.cancel.set()
        errors = []
        for callback in reversed(self._cancellations):
            try:
                callback()
            except Exception as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup('TOOL_PLUGIN_CANCEL_FAILED', errors)

    def close(self):
        try:
            self.request_cancel()
        finally:
            self._resources.close()


class ToolPluginRegistry:
    '''保存可信工具插件；示例：registry.register(registration) 后调用 catalog()。'''

    def __init__(self) -> None:
        '''建立空目录；示例：registry = ToolPluginRegistry()。'''
        self._plugins: dict[str, ToolPluginRegistration] = {}

    def register(self, plugin: ToolPluginRegistration) -> None:
        '''校验元数据与配置协议后登记；示例：registry.register(registration)。'''
        manifest = plugin.manifest
        if (
            manifest.api_version != API_VERSION
            or not re.fullmatch(r'[a-z][a-z0-9_.-]{0,95}', manifest.id)
            or not manifest.version
            or manifest.id in self._plugins
            or not callable(plugin.create)
            or inspect.iscoroutinefunction(plugin.create)
            or len(set(manifest.requires)) != len(manifest.requires)
        ):
            raise ValueError('INVALID_TOOL_PLUGIN')
        validate_plugin_metadata(
            manifest.id, getattr(manifest, 'name', None), getattr(manifest, 'description', None)
        )
        declared = [tool.id for tool in manifest.tools if isinstance(tool, ToolInfo)]
        if len(declared) != len(manifest.tools) or len(set(declared)) != len(declared):
            raise ValueError('INVALID_TOOL_CATALOG')
        existing = {tool.id for item in self._plugins.values() for tool in item.manifest.tools}
        if existing.intersection(declared):
            raise ValueError('DUPLICATE_TOOL_CATALOG_NAME')
        if (not isinstance(manifest.skills, tuple)
                or any(not isinstance(identifier, str) or not identifier.strip()
                       or identifier.strip().casefold() == 'list all' for identifier in manifest.skills)
                or len(set(manifest.skills)) != len(manifest.skills)):
            raise ValueError('INVALID_SKILL_CATALOG')
        Draft7Validator.check_schema(plugin.config_schema)
        self._plugins[manifest.id] = plugin

    def discover(self):
        for entry in entry_points(group='agent_org.tools'):
            self.register(entry.load()())

    def catalog(self):
        return [{**asdict(plugin.manifest), 'config_schema': deepcopy(plugin.config_schema)}
                for plugin in self._plugins.values()]

    def resolve(self, selections, services):
        """Validate the complete composition before a factory acquires resources."""
        resolved, seen = [], set()
        for selection in selections:
            identifier = selection['id']
            if identifier in seen:
                raise ValueError('DUPLICATE_TOOL_PLUGIN: ' + identifier)
            seen.add(identifier)
            plugin = self._plugins.get(identifier)
            if plugin is None:
                raise ValueError('UNKNOWN_TOOL_PLUGIN: ' + identifier)
            if selection.get('version') not in (None, plugin.manifest.version):
                raise ValueError('TOOL_PLUGIN_VERSION_MISMATCH: ' + identifier)
            missing = set(plugin.manifest.requires) - set(services)
            if missing:
                raise ValueError('TOOL_PLUGIN_SERVICE_UNAVAILABLE: ' + identifier + ': ' + ', '.join(sorted(missing)))
            config = selection.get('config', {})
            # Configuration is persisted JSON, never arbitrary in-process objects.
            config = json.loads(json.dumps(config, allow_nan=False))
            if not isinstance(config, dict) or not Draft7Validator(plugin.config_schema).is_valid(config):
                raise ValueError('INVALID_TOOL_PLUGIN_CONFIG: ' + identifier)
            resolved.append((plugin, {'id': identifier, 'version': plugin.manifest.version, 'config': config}))
        return resolved


@dataclass
class _Mounted:
    context: ToolPluginContext
    contribution: ToolContribution
    selection: dict
    manifest: ToolPluginManifest


class ToolPluginSession:
    """One conversation's plugins; adapters borrow their contributed functions.

    Start/close are host lifecycle operations and must occur outside tool
    dispatch. The host drains calls before close. request_cancel is the prompt
    nonblocking signal while calls are in flight.
    """
    def __init__(self, registry):
        self.registry = registry
        self._mounted = {}
        self._lock = RLock()
        self._closing = RLock()
        self._cleanup_error = None
        self._attachments = {}

    def state(self, identifier):
        with self._lock:
            mounted = self._mounted.get(identifier)
            return mounted.contribution.state if mounted else None

    @contextmanager
    def mount(self, selections, services):
        """Retain resources across adapters; roll back new mounts on setup failure."""
        if self._cleanup_error is not None:
            raise RuntimeError('TOOL_PLUGIN_CLEANUP_UNCONFIRMED') from self._cleanup_error
        resolved = self.registry.resolve(selections, services)
        selected = {row['id'] for _, row in resolved}
        if set(self._mounted) - selected:
            raise ValueError('TOOL_PLUGIN_COMPOSITION_CHANGED')
        created = []
        try:
            for plugin, selection in resolved:
                identifier = plugin.manifest.id
                existing = self._mounted.get(identifier)
                if existing:
                    if existing.selection != selection:
                        raise ValueError('TOOL_PLUGIN_COMPOSITION_CHANGED: ' + identifier)
                    continue
                context = ToolPluginContext({key: services[key] for key in plugin.manifest.requires})
                try:
                    contribution = plugin.create(context, deepcopy(selection['config']))
                    if not isinstance(contribution, ToolContribution):
                        raise TypeError('INVALID_TOOL_PLUGIN_CONTRIBUTION: ' + identifier)
                    # Normalize and validate before publication, including lazy tools.
                    contribution = ToolContribution(
                        tuple(tool_spec(tool, plugin_id=identifier) for tool in contribution.tools),
                        MappingProxyType({key: tuple(tool_spec(tool, plugin_id=identifier) for tool in values)
                                          for key, values in contribution.skill_tools.items()}), contribution.state,
                        tuple(SkillSpec(skill.id, skill.description, skill.content,
                                        tuple(tool_spec(tool, plugin_id=identifier) for tool in skill.tools))
                              for skill in contribution.skills), contribution.before_disable)
                    actual = {spec.name for spec in (
                        *contribution.tools,
                        *(spec for values in contribution.skill_tools.values() for spec in values),
                        *(spec for skill in contribution.skills for spec in skill.tools),
                    )}
                    if plugin.manifest.tools and actual != {tool.id for tool in plugin.manifest.tools}:
                        raise ValueError('TOOL_CATALOG_MISMATCH: ' + identifier)
                    actual_skills = {*contribution.skill_tools, *(skill.id for skill in contribution.skills)}
                    if plugin.manifest.skills and actual_skills != set(plugin.manifest.skills):
                        raise ValueError('SKILL_CATALOG_MISMATCH: ' + identifier)
                except BaseException as startup_error:
                    try:
                        context.close()
                    except Exception as cleanup_error:
                        self._cleanup_error = cleanup_error
                        raise BaseExceptionGroup('TOOL_PLUGIN_SETUP_AND_CLEANUP_FAILED', [startup_error, cleanup_error])
                    raise
                with self._lock:
                    self._mounted[identifier] = _Mounted(context, contribution, selection, plugin.manifest)
                created.append(identifier)
            # Check duplicates across eager/lazy contributions before creating an adapter.
            names, skills = set(), set()
            for mounted in self._mounted.values():
                contribution = mounted.contribution
                for skill_id in (*contribution.skill_tools, *(skill.id for skill in contribution.skills)):
                    if skill_id in skills:
                        raise ValueError('DUPLICATE_TOOL_PLUGIN_SKILL: ' + skill_id)
                    skills.add(skill_id)
                for spec in (*contribution.tools, *(spec for values in contribution.skill_tools.values() for spec in values),
                             *(spec for skill in contribution.skills for spec in skill.tools)):
                    if spec.name in names:
                        raise ValueError('Duplicate tool name: ' + spec.name)
                    names.add(spec.name)
            # The host has drained the previous adapter before resuming. Do not
            # clear cancellation until the entire composition has been checked.
            for mounted in self._mounted.values():
                mounted.context.cancel.clear()
            yield self
        except BaseException as startup_error:
            try:
                self._close_ids(created)
            except Exception as cleanup_error:
                raise BaseExceptionGroup('TOOL_PLUGIN_SETUP_AND_CLEANUP_FAILED', [startup_error, cleanup_error])
            raise

    def skill_tools(self):
        return {key: specs for mounted in self._mounted.values()
                for key, specs in mounted.contribution.skill_tools.items()}

    def attach(
        self, adapter: "ToolAdapter", *, state: "WorkerToolState | None" = None,
    ) -> Callable[[], None]:
        '''按适配器增量装配，失败只撤销新内容；示例：新插件启用后再次 attach(adapter)。'''
        worker = adapter.worker_state(state)
        key = worker
        existing = self._attachments.get(key, {})
        handles = {}
        with ExitStack() as stack:
            for identifier, mounted in self._mounted.items():
                if identifier in existing:
                    continue
                contribution = mounted.contribution
                with ExitStack() as owned:
                    worker.bind_skill_tools(contribution.skill_tools)
                    owned.callback(worker.release_skill_tools, contribution.skill_tools)
                    owned.callback(worker.register_skills(contribution.skills))
                    owned.callback(worker.register_plugin(
                        mounted.manifest, contribution.tools,
                        before_disable=contribution.before_disable,
                        lazy_tools=tuple(spec for values in contribution.skill_tools.values() for spec in values)
                                   + tuple(spec for skill in contribution.skills for spec in skill.tools),
                        skill_ids=(*contribution.skill_tools, *(skill.id for skill in contribution.skills)),
                    ))
                    handles[identifier] = owned.pop_all().close
                    stack.callback(handles[identifier])
            # 全部插件到位后核对说明与依赖，失败时撤销整次装配。
            adapter._build_snapshot(worker)
            with self._lock:
                self._attachments[key] = {**existing, **handles}
            def detach():
                with self._lock:
                    remaining = self._attachments.pop(key, {})
                with ExitStack() as cleanup:
                    for remove in remaining.values():
                        cleanup.callback(remove)
            if not existing:
                stack.callback(lambda: self._attachments.pop(key, None))
                worker.add_cleanup(detach)
            stack.pop_all()
            return detach

    def request_cancel(self):
        with self._lock:
            contexts = [item.context for item in self._mounted.values()]
        errors = []
        for context in contexts:
            try:
                context.request_cancel()
            except Exception as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup('TOOL_PLUGIN_CANCEL_FAILED', errors)

    def close_transient(self):
        self._close_ids([key for key, item in self._mounted.items() if item.manifest.restart_on_stop])

    def close(self):
        self._close_ids(list(self._mounted))

    def _close_ids(self, identifiers):
        with self._closing:
            self._close_serial(identifiers)

    def _close_serial(self, identifiers):
        if self._cleanup_error is not None:
            # Still attempt cleanup of all other resources before reporting it.
            previous = self._cleanup_error
        else:
            previous = None
        errors = []
        for identifier in reversed(identifiers):
            with self._lock:
                mounted = self._mounted.pop(identifier, None)
                removals = [remove for handles in self._attachments.values()
                            if (remove := handles.pop(identifier, None)) is not None]
            for remove in removals:
                try:
                    remove()
                except Exception as error:
                    errors.append(error)
            if mounted:
                try:
                    mounted.context.close()
                except Exception as error:
                    errors.append(error)
        with self._lock:
            self._attachments = {key: handles for key, handles in self._attachments.items() if handles}
        if errors:
            self._cleanup_error = ExceptionGroup('TOOL_PLUGIN_CLEANUP_FAILED', errors)
            raise self._cleanup_error
        if previous is not None:
            raise RuntimeError('TOOL_PLUGIN_CLEANUP_UNCONFIRMED') from previous
