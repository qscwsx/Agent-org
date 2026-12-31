'''协调能力组件的装配顺序、数据交接、回滚与释放。'''
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path

from .domain import CapabilityDomain
from .plugins.legacy import load_local
from .plugins.loader import directory_source, legacy_entries
from .plugins.manager import PluginFactory, PluginManager, describe_plugin
from .plugins.packages import Package, packages
from .skills.manager import SkillManager
from .sources import DirectoryEntry
from .tools import loading
from .tools.builtin import builtin_definitions
from .tools.contracts import ToolSpec, check_tool_fields, tool_spec
from .tools.plugins import ToolPluginContext, ToolPluginManifest
from .tools.registry import ToolRegistry


class CapabilityManager:
    '''协调一个 domain 的公共目录，失败时逆序回收。每个域只能创建一次。

    skills_directory 默认 None，扫描包内目录。可选关键字 functions 替换默认常驻来源。
    plugin_factories 仅为默认目录提供显式受信的工厂，默认不导入插件实现。
    例如 cm = CapabilityManager(CapabilityDomain())，使用完毕后调用 cm.close()。
    '''

    def __init__(
        self,
        domain: CapabilityDomain,
        skills_directory: str | Path | None = None,
        *,
        functions: Sequence[Callable] | None = None,
        plugin_factories: Mapping[str, PluginFactory] | None = None,
    ) -> None:
        domain.claim('capabilities')
        self.domain: CapabilityDomain = domain
        self.skills: SkillManager = SkillManager(domain)
        self.plugins: PluginManager = PluginManager(domain)
        self.registry: ToolRegistry = ToolRegistry(domain)
        self._resources: ExitStack = ExitStack()
        self._packages: dict[str, ExitStack] = {}
        self.local_entries: list[DirectoryEntry] = []
        self.builtin_names: frozenset[str]
        self._resources.callback(self.registry.release)
        self._resources.callback(self.skills.close)
        try:
            self._discover(skills_directory, functions, plugin_factories)
        except BaseException:
            self.close()
            raise

    def _discover(
        self,
        skills_directory: str | Path | None,
        functions: Sequence[Callable] | None,
        plugin_factories: Mapping[str, PluginFactory] | None,
    ) -> None:
        directory = directory_source(skills_directory)
        default = functions is None and directory is None
        if functions is not None:
            self._publish(self._resources, tuple(tool_spec(value) for value in functions))
        elif directory is not None:
            self._legacy(directory)
        builtins = tuple(builtin_definitions(include_common=default))
        self.builtin_names = frozenset(spec.name for _, spec in builtins)
        for manifest, spec in builtins:
            self._register(manifest, (spec,))
        if default:
            root = loading.CAPABILITIES_ROOT
            self.skills.index(root / 'skills')
            for package in packages(root / 'plugins'):
                factory = self.plugins.factory_for(package, plugin_factories)
                self._mount(package, factory)
        self.plugins.verify_sources(plugin_factories)

    def _publish(self, owner: ExitStack, tools: tuple[ToolSpec, ...]) -> None:
        check_tool_fields([spec.function for spec in tools])
        owner.callback(self.registry.register(tools))

    def _register(
        self, manifest: ToolPluginManifest, tools: tuple[ToolSpec, ...],
        skills: tuple[str, ...] = (),
    ) -> None:
        record = describe_plugin(manifest, tuple(spec.name for spec in tools), skill_ids=skills)
        self._resources.callback(self.plugins.register(record))
        self._publish(self._resources, tools)

    def _legacy(self, directory: Path) -> None:
        for common, entry in legacy_entries(directory):
            if not common:
                self._resources.callback(self.skills.register((entry,)))
                if entry.manifest is not None:
                    self._register(entry.manifest, (), (entry.id,))
                continue
            if entry.manifest is None:
                continue
            if entry.before_disable:
                # 只登记一次公共归属，带停用检查的旧入口仍按会话隔离模块状态。
                record = describe_plugin(entry.manifest, entry.function_names)
                self._resources.callback(self.plugins.register(record))
                self.local_entries.append(entry)
                continue
            offer = load_local(entry)
            self._resources.callback(offer.release)
            self._register(entry.manifest, offer.specs)

    def _mount(self, package: Package, factory: PluginFactory | None) -> None:
        identifier = package.manifest.id
        with ExitStack() as rollback:
            context = ToolPluginContext()
            rollback.callback(context.close)
            ids = self.skills.index(package.root, identifier)
            rollback.callback(self.skills.revoke, ids)
            record, specs = self.plugins.prepare(package, ids, factory, context)
            rollback.callback(self.plugins.register(record))
            self._publish(rollback, specs)
            resources = rollback.pop_all()
            self._packages[identifier] = resources
            self._resources.callback(resources.close)

    def unload_plugin(self, identifier: str) -> None:
        '''撤销 identifier 的公共成员再释放资源。在途或停用被拒时可重试。

        例如 unload_plugin('office') 成功后，同域的所有查询均不再返回该插件。
        '''
        with self.domain.lock:
            self.plugins.check_unload(identifier, set(self.domain.inflight))
            self._packages.pop(identifier).close()

    def close(self) -> None:
        '''所有私有作用域结束后调用。例如 cm.close() 逆序回收目录与资源。'''
        self._resources.close()
        self._packages.clear()
        self.local_entries.clear()
