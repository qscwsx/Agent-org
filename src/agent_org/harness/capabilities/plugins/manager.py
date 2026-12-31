'''管理公共插件目录、贡献和停用条件。组件只接收清单、名称和实现定义。'''
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import inspect
from types import MappingProxyType

from ..domain import CapabilityDomain
from ..tools.contracts import ToolSpec, tool_spec
from ..tools.plugins import ToolContribution, ToolPluginContext, ToolPluginManifest
from .packages import Package


PluginFactory = Callable[[ToolPluginContext], ToolContribution]


@dataclass(frozen=True)
class PluginRecord:
    '''插件成员、发布条件和资源检查。受绑定限制的工具不可直接发布。'''

    manifest: ToolPluginManifest
    names: tuple[str, ...]
    eager_names: tuple[str, ...]
    before_disable: Callable[[], None] | None
    skill_ids: tuple[str, ...] = ()
    bindings: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    gated: bool = False


def describe_plugin(
    manifest: ToolPluginManifest,
    names: Sequence[str],
    *,
    skill_ids: Sequence[str] = (),
    before_disable: Callable[[], None] | None = None,
    gated: bool = False,
) -> PluginRecord:
    '''按 manifest 核对实际工具 names。例如 describe_plugin(meta, ('echo',))。

    skill_ids 默认无成员，before_disable 默认为空，gated 为真时工具须通过技能绑定发布。
    名称冲突、与清单不符或停用检查无效时拒绝装配。
    '''
    declared = tuple(info.id for info in manifest.tools) or tuple(names)
    if (
        set(names) != set(declared)
        or len(names) != len(set(names))
        or before_disable is not None
        and (not callable(before_disable) or inspect.iscoroutinefunction(before_disable))
    ):
        raise ValueError('INVALID_TOOL_PLUGIN_CONTRIBUTION: ' + manifest.id)
    return PluginRecord(
        manifest, declared, () if gated else tuple(names), before_disable, tuple(skill_ids),
        gated=gated,
    )


class PluginManager:
    '''持有一个 domain 的公共插件记录。例如 PluginManager(domain).entries 初始为空。'''

    def __init__(self, domain: CapabilityDomain) -> None:
        domain.claim('plugins')
        self._entries: dict[str, PluginRecord] = {}
        self.entries: Mapping[str, PluginRecord] = MappingProxyType(self._entries)

    @staticmethod
    def factory_for(
        package: Package, sources: Mapping[str, PluginFactory] | None,
    ) -> PluginFactory | None:
        """从可选 sources 中按 package 的实际身份获取工厂。例如 factory_for(pkg, None)。"""
        return None if sources is None else sources.get(package.manifest.id)

    def verify_sources(self, sources: Mapping[str, PluginFactory] | None) -> None:
        """拒绝未匹配目录的工厂。例如 verify_sources(None) 表示没有提供工厂。"""
        known = {key for key, row in self.entries.items() if row.gated}
        if sources and set(sources) - known:
            raise ValueError('UNKNOWN_PLUGIN_FACTORY: ' + ', '.join(sorted(set(sources) - known)))

    def prepare(
        self,
        package: Package,
        skills: tuple[str, ...],
        factory: PluginFactory | None,
        context: ToolPluginContext,
    ) -> tuple[PluginRecord, tuple[ToolSpec, ...]]:
        '''用实际发现的 skills 核对 package，只有显式提供的 factory 能贡献实现。

        context 由装配方在失败或卸载时关闭。例如 prepare(pkg, ids, None, ctx)
        用于无工具的文档包。跨插件引用或未知成员导致整组失败。
        '''
        identifier = package.manifest.id
        if identifier in self.entries:
            raise ValueError('DUPLICATE_TOOL_PLUGIN: ' + identifier)
        offer = ToolContribution() if factory is None else factory(context)
        if not isinstance(offer, ToolContribution):
            raise ValueError('INVALID_TOOL_PLUGIN_CONTRIBUTION: ' + identifier)
        specs = tuple(tool_spec(value, plugin_id=identifier) for value in offer.tools)
        record = describe_plugin(
            package.manifest, tuple(spec.name for spec in specs),
            before_disable=offer.before_disable, skill_ids=skills, gated=True,
        )
        for name, tools in package.bindings.items():
            if name not in skills:
                raise ValueError('UNKNOWN_PLUGIN_SKILL: ' + name)
            for tool in tools:
                if tool not in record.names:
                    raise ValueError(f'UNKNOWN_PLUGIN_TOOL: {name} -> {tool}')
        return replace(record, bindings=package.bindings), specs

    def register(self, record: PluginRecord) -> Callable[[], None]:
        '''登记 record 并返回撤销函数。例如 undo = register(record)，重名拒绝覆盖。'''
        identifier = record.manifest.id
        if identifier in self.entries:
            raise ValueError('DUPLICATE_TOOL_PLUGIN: ' + identifier)
        occupied = {name for item in self.entries.values() for name in item.names}
        duplicates = occupied.intersection(record.names)
        if duplicates:
            raise ValueError('Duplicate tool name: ' + ', '.join(sorted(duplicates)))
        self._entries[identifier] = record

        def remove() -> None:
            if self._entries.get(identifier) is record:
                del self._entries[identifier]

        return remove

    def check_unload(self, identifier: str, busy: set[str]) -> None:
        '''按 identifier 和在途名称 busy 检查停用条件。示例 check_unload('office', set())。

        仅允许卸载目录插件。检查抛错时未消耗资源和撤销句柄。
        '''
        record = self.entries[identifier]
        if not record.gated:
            raise ValueError('PLUGIN_NOT_UNLOADABLE: ' + identifier)
        if busy.intersection(record.names):
            raise ValueError('PLUGIN_BUSY: ' + identifier)
        if record.before_disable is not None:
            record.before_disable()
