'''发现可信工具插件，校验身份与展示元数据，并管理会话范围的插件资源。

工作空间和模型只选择已注册标识与 JSON 配置；工厂同步运行，异步操作由插件服务拥有。
'''
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from importlib.metadata import entry_points
import inspect
import json
import re
from threading import Event
from types import MappingProxyType
from jsonschema import Draft7Validator

from ...plugin_metadata import validate_plugin_metadata
from .contracts import SkillSpec, ToolInfo, ToolSpec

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
        self._registrations: dict[str, ToolPluginRegistration] = {}

    def register(self, plugin: ToolPluginRegistration) -> None:
        '''校验元数据与配置协议后登记；示例：registry.register(registration)。'''
        manifest = plugin.manifest
        if (
            manifest.api_version != API_VERSION
            or not re.fullmatch(r'[a-z][a-z0-9_.-]{0,95}', manifest.id)
            or not manifest.version
            or manifest.id in self._registrations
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
        existing = {
            tool.id for item in self._registrations.values() for tool in item.manifest.tools
        }
        if existing.intersection(declared):
            raise ValueError('DUPLICATE_TOOL_CATALOG_NAME')
        if (
            not isinstance(manifest.skills, tuple)
            or any(not isinstance(item, str) or not item.strip() for item in manifest.skills)
            or len(set(manifest.skills)) != len(manifest.skills)
        ):
            raise ValueError('INVALID_SKILL_CATALOG')
        Draft7Validator.check_schema(plugin.config_schema)
        self._registrations[manifest.id] = plugin

    def discover(self):
        for entry in entry_points(group='agent_org.tools'):
            self.register(entry.load()())

    def catalog(self):
        return [{**asdict(plugin.manifest), 'config_schema': deepcopy(plugin.config_schema)}
                for plugin in self._registrations.values()]

    def resolve(self, selections, services):
        """Validate the complete composition before a factory acquires resources."""
        resolved, seen = [], set()
        for selection in selections:
            identifier = selection['id']
            if identifier in seen:
                raise ValueError('DUPLICATE_TOOL_PLUGIN: ' + identifier)
            seen.add(identifier)
            plugin = self._registrations.get(identifier)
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
