'''原子注册会话工具，并按注册时的身份撤销或更新。'''
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from collections.abc import Callable, Collection, Mapping, Sequence

from ..domain import CapabilityDomain
from .contracts import ToolSpec, prepare_definitions, tool_spec, transform_tool


@dataclass(frozen=True, eq=False)
class _Entry:
    """保留定义所有者和本次注册身份，宿主包装不改变撤销句柄。"""

    spec: ToolSpec
    owner: ToolSpec
    ticket: object = field(default_factory=object)

    def transformed(self, transform: Callable) -> '_Entry':
        """在本作用域包装调用，例如 entry.transformed(reviewer_filter)。"""
        function = transform_tool(self.spec.function, transform)
        return replace(self, spec=self.spec.with_function(function))


class ToolNamespace:
    """公共定义上的私有名称空间。例如 scope.register([echo]) 只影响本 Worker。"""

    def __init__(self, common: Mapping[str, _Entry], domain: CapabilityDomain) -> None:
        """引用宿主的只读公共表并创建空的私有增量。"""
        self._common: Mapping[str, _Entry] = common
        self._entries: dict[str, _Entry] = {}
        self._permitted: frozenset[str] | None = None
        self.domain: CapabilityDomain = domain
        self._lock = domain.lock
        self._versions: dict[str, object] = {}
        self._transforms: dict[str, tuple[Callable, ...]] = {}

    def specs(self) -> tuple[ToolSpec, ...]:
        """枚举当前定义。公共定义的包装只在构造本步视图时生效。"""
        with self._lock:
            result: list[ToolSpec] = []
            for name, entry in {**self._common, **self._entries}.items():
                if self._permitted is not None and name not in self._permitted:
                    continue
                for transform in self._transforms.get(name, ()):
                    entry = entry.transformed(transform)
                result.append(entry.spec)
            return tuple(result)

    def identities(self, names: Collection[str]) -> dict[str, object]:
        """用登记身份和局部权限版本共同标识资格。例如 identities({'echo'})。"""
        with self._lock:
            entries = {**self._common, **self._entries}
            return {
                name: (entries[name].ticket, self._versions.get(name))
                for name in names if name in entries
            }

    def renew(self, names: Collection[str]) -> None:
        """只更新 names 中的工具版本。例如 renew({'echo'}) 使该工具旧快照失效。"""
        with self._lock:
            for name in names:
                self._versions[name] = object()

    def wrapped(self, name: str) -> bool:
        """按名识别每步构造的临时包装，资格由登记身份和版本共同决定。"""
        return name in self._transforms

    def register(self, values: Sequence[ToolSpec | Callable]) -> Callable[[], None]:
        """原子注册一组工具，返回按注册身份撤销的句柄。例如 remove = scope.register([echo])。"""
        specs = tuple(tool_spec(value) for value in values)
        with self._lock:
            pending: dict[str, _Entry] = {}
            occupied = {**self._common, **self._entries}
            ids = {entry.spec.id for entry in occupied.values()}
            for spec, published in prepare_definitions(specs):
                existing = occupied.get(spec.name)
                if existing is not None:
                    if spec.name not in self._common and existing.owner == spec:
                        continue
                    raise ValueError('Duplicate tool name: ' + spec.name)
                if spec.id in ids:
                    raise ValueError('Duplicate tool ID: ' + spec.id)
                # 所有注册入口按本次配置创建发布函数。原始定义仍用于撤销和增量替换。
                pending[spec.name] = _Entry(published, spec)
                ids.add(spec.id)
            self._entries.update(pending)

        def dispose() -> None:
            """仅撤销这次发布的定义，不触碰其他作用域和后续同名注册。"""
            with self._lock:
                for name, entry in pending.items():
                    current = self._entries.get(name)
                    if current is not None and current.ticket is entry.ticket:
                        del self._entries[name]
        return dispose

    def replace_owned(
        self, previous: Sequence[ToolSpec], current: Sequence[ToolSpec],
        transforms: Sequence[Callable] = (),
    ) -> None:
        """原子更新一项服务的工具集合。例如 scope.replace_owned(old, new)。"""
        with self._lock:
            original = self._entries
            self._entries = original.copy()
            try:
                # 同一远端目录只调整选择时，保留仍由同一对象拥有的条目和包装。
                retained: set[str] = set()
                replacements = {spec.name: spec for spec in current}
                for spec in previous:
                    entry = self._entries.get(spec.name)
                    if entry is not None and entry.owner is spec:
                        if replacements.get(spec.name) is spec:
                            retained.add(spec.name)
                        else:
                            del self._entries[spec.name]
                added = [spec for spec in current if spec.name not in retained]
                self.register(added)
                for spec in added:
                    for transform in transforms:
                        entry = self._entries[spec.name]
                        self._entries[spec.name] = entry.transformed(transform)
            except BaseException:
                self._entries = original
                raise

    def release(self) -> None:
        """归还本 Worker 的定义引用。例如关闭且在途调用已排空时调用。"""
        with self._lock:
            self._common = {}
            self._entries.clear()
            self._versions.clear()
            self._transforms.clear()

    def restrict(self, allowed: Collection[str], transform: Callable | None = None) -> None:
        """收紧此作用域的选择。例如 scope.restrict({'skill'}) 不修改公共表。"""
        with self._lock:
            selected = frozenset(allowed)
            if self._permitted is not None:
                selected &= self._permitted
            if transform:
                affected = selected.intersection(self._common.keys() | self._entries.keys())
                for name in affected:
                    self._transforms[name] = (*self._transforms.get(name, ()), transform)
                self.renew(affected)
            self._permitted = selected


class ToolRegistry(ToolNamespace):
    """宿主唯一的公共表。例如 registry = ToolRegistry(domain)，发布后用 fork() 打开会话视图。"""

    def __init__(self, domain: CapabilityDomain) -> None:
        """建立公共注册范围。宿主完成装配后，Worker 只读公共表。"""
        domain.claim('registry')
        super().__init__({}, domain)

    def fork(self) -> ToolNamespace:
        """引用公共定义且只存储会话增量。例如 scope = registry.fork()。"""
        return ToolNamespace(MappingProxyType(self._entries), self.domain)
