'''注册可信上下文策略并管理会话资源；示例：registry.create(id, config, context)。'''
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from importlib.metadata import entry_points
import inspect
import json
from pathlib import Path
import re
from threading import Event

from jsonschema import Draft7Validator

from ..plugin_metadata import validate_plugin_metadata
from .policy import ContextPolicy

API_VERSION = 1


@dataclass(frozen=True)
class ContextCommand:
    '''声明手动压缩入口，界面样式由宿主提供；示例：ContextCommand('context.compact', 'compact', ...)。'''

    id: str
    command: str
    name: str
    description: str


@dataclass(frozen=True)
class ContextPluginManifest:
    '''声明策略身份和可选的手动操作；示例：ContextPluginManifest('example.context', '上下文', '准备历史。')。'''

    id: str
    name: str
    description: str
    version: str = '1'
    api_version: int = API_VERSION
    compact: ContextCommand | None = None


class ContextPluginContext:
    '''提供可信布局和资源归属，不提供整个 Runtime；示例：context.own(client, close=client.close)。'''

    def __init__(self, layout: object, conversation_path: Path) -> None:
        '''创建会话级资源作用域；示例：ContextPluginContext(layout, session.output_path)。'''
        self.layout = layout
        self.conversation_path = conversation_path
        self.cancel = Event()
        self._resources = ExitStack()
        self._cancellations: list[Callable[[], object]] = []

    def own(self, resource: object, *, close: Callable[[], object],
            request_cancel: Callable[[], object] | None = None) -> object:
        '''立即登记资源，工厂失败时逆序清理；示例：context.own(resource, close=resource.close)。'''
        if not callable(close) or inspect.iscoroutinefunction(close):
            raise TypeError('CONTEXT_CLEANUP_MUST_BE_SYNCHRONOUS')
        if request_cancel is not None:
            if not callable(request_cancel) or inspect.iscoroutinefunction(request_cancel):
                raise TypeError('CONTEXT_CANCEL_MUST_BE_SYNCHRONOUS')
            self._cancellations.append(request_cancel)
        self._resources.callback(close)
        return resource

    def request_cancel(self) -> None:
        '''广播协作取消，不等待耗时清理；示例：context.request_cancel()。'''
        if self.cancel.is_set():
            return
        self.cancel.set()
        errors: list[Exception] = []
        for callback in reversed(self._cancellations):
            try:
                callback()
            except Exception as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup('CONTEXT_CANCEL_FAILED', errors)

    def close(self) -> None:
        '''在执行退出后关闭已登记资源；示例：context.close()。'''
        try:
            self.request_cancel()
        finally:
            self._resources.close()


@dataclass(frozen=True)
class ContextPluginRegistration:
    '''同步工厂返回策略或明确的不可用空值；示例：ContextPluginRegistration(manifest, create)。'''

    manifest: ContextPluginManifest
    create: Callable[[ContextPluginContext, dict[str, object]], ContextPolicy | None]
    config_schema: dict[str, object] = field(default_factory=lambda: {
        'type': 'object', 'properties': {}, 'additionalProperties': False,
    })


@dataclass
class ContextBinding:
    '''会话持有策略及资源作用域；示例：binding.close() 在会话结束后释放。'''

    manifest: ContextPluginManifest
    policy: ContextPolicy | None
    context: ContextPluginContext
    closed: bool = False
    cleanup_error: Exception | None = None

    def close(self) -> None:
        '''幂等关闭；清理失败保留失败事实，不把资源视为已释放。'''
        if self.cleanup_error is not None:
            raise RuntimeError('CONTEXT_CLEANUP_UNCONFIRMED') from self.cleanup_error
        if not self.closed:
            try:
                self.context.close()
            except Exception as error:
                self.cleanup_error = error
                raise
            self.closed = True


class ContextPluginRegistry:
    '''发现已安装策略包，不扫描用户项目；示例：registry.register(registration)。'''

    def __init__(self) -> None:
        '''建立独立注册表；示例：ContextPluginRegistry()。'''
        self._plugins: dict[str, ContextPluginRegistration] = {}

    def register(self, plugin: ContextPluginRegistration) -> None:
        '''复用统一元数据规则并校验工厂；示例：register(package.registration())。'''
        manifest = plugin.manifest
        if (type(manifest.api_version) is not int or manifest.api_version != API_VERSION
                or not re.fullmatch(r'[a-z][a-z0-9_.-]{0,95}', manifest.id)
                or manifest.id in self._plugins or not isinstance(manifest.version, str)
                or not manifest.version.strip()):
            raise ValueError('INVALID_CONTEXT_PLUGIN')
        validate_plugin_metadata(manifest.id, manifest.name, manifest.description)
        if not callable(plugin.create) or inspect.iscoroutinefunction(plugin.create):
            raise ValueError('INVALID_CONTEXT_FACTORY')
        inspect.signature(plugin.create).bind(None, {})
        if manifest.compact is not None:
            command = manifest.compact
            validate_plugin_metadata(command.id, command.name, command.description)
            if (not re.fullmatch(r'[a-z][a-z0-9_.-]{0,95}', command.id)
                    or not re.fullmatch(r'[a-z][a-z0-9_-]{0,47}', command.command)):
                raise ValueError('INVALID_CONTEXT_COMMAND')
        Draft7Validator.check_schema(plugin.config_schema)
        self._plugins[manifest.id] = plugin

    def discover(self) -> None:
        '''加载显式安装的 entry point；示例：registry.discover()。'''
        for entry in entry_points(group='penetration_agent.contexts'):
            self.register(entry.load()())

    def get(self, identifier: str, version: str | None = None) -> ContextPluginRegistration:
        '''查找并验证保存的版本；示例：get('builtin.memory', '1')。'''
        plugin = self._plugins.get(identifier)
        if plugin is None:
            raise ValueError('UNKNOWN_CONTEXT_PLUGIN: ' + identifier)
        if version is not None and version != plugin.manifest.version:
            raise ValueError('CONTEXT_PLUGIN_VERSION_MISMATCH: ' + identifier)
        return plugin

    def validate_config(self, plugin: ContextPluginRegistration,
                        config: Mapping[str, object]) -> dict[str, object]:
        '''验证非敏感 JSON 配置，发现时不创建连接；示例：validate_config(plugin, {})。'''
        value = json.loads(json.dumps(config, allow_nan=False))
        if not isinstance(value, dict) or not Draft7Validator(plugin.config_schema).is_valid(value):
            raise ValueError('INVALID_CONTEXT_PLUGIN_CONFIG: ' + plugin.manifest.id)
        return value

    def catalog(self) -> list[dict[str, object]]:
        '''只读取声明，不启动工厂；示例：GET /api/context-plugins 使用 catalog()。'''
        return [{**asdict(plugin.manifest), 'config_schema': plugin.config_schema}
                for plugin in self._plugins.values()]

    def create(self, identifier: str, config: Mapping[str, object], context: ContextPluginContext,
               version: str | None = None) -> ContextBinding:
        '''构造一次会话策略，任何初始化失败都回滚资源；示例：create(id, {}, context)。'''
        try:
            plugin = self.get(identifier, version)
            policy = plugin.create(context, self.validate_config(plugin, config))
            if policy is not None:
                methods = {'turn': (None,), 'prepare': (None,),
                           'remember_request': (None, {}, None), 'can_recover': (Exception(),)}
                if plugin.manifest.compact is not None:
                    methods['compact'] = (None,)
                for name, arguments in methods.items():
                    method = getattr(policy, name, None)
                    if not callable(method) or inspect.iscoroutinefunction(method):
                        raise TypeError('CONTEXT_CONTRACT_INCOMPLETE: ' + name)
                    keywords = ({'model': None, 'cancelled': lambda: False,
                                 'previous_usage': None, 'force': False} if name == 'prepare' else {})
                    inspect.signature(method).bind(*arguments, **keywords)
            return ContextBinding(plugin.manifest, policy, context)
        except BaseException as error:
            try:
                context.close()
            except Exception as cleanup:
                raise BaseExceptionGroup('CONTEXT_SETUP_AND_CLEANUP_FAILED', [error, cleanup])
            raise
