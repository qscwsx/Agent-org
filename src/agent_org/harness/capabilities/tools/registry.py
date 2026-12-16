'''原子注册会话工具，并按注册时的身份撤销或更新。'''
from dataclasses import dataclass, field, replace
from threading import RLock
from collections.abc import Callable, Collection, Sequence

from .contracts import ToolSpec, tool_spec, transform_tool


@dataclass(frozen=True)
class _Entry:
    """保留定义所有者和本次注册身份，宿主包装不改变撤销句柄。"""

    spec: ToolSpec
    owner: ToolSpec
    ticket: object = field(default_factory=object)

    def transformed(self, transform: Callable) -> '_Entry':
        """在本作用域包装调用，例如 entry.transformed(reviewer_filter)。"""
        return replace(self, spec=self.spec.with_function(transform_tool(self.spec.function, transform)))


class ToolNamespace:
    """公共定义上的私有名称空间。例如 scope.register([echo]) 只影响本 Worker。"""

    def __init__(self, common: dict[str, _Entry]) -> None:
        """引用宿主的只读公共表并创建空的私有增量。"""
        self._common = common
        self._entries: dict[str, _Entry] = {}
        self._permitted: frozenset[str] | None = None
        self._lock = RLock()

    def specs(self) -> tuple[ToolSpec, ...]:
        """枚举该作用域的有效定义，例如 scope.specs()。"""
        with self._lock:
            entries = {**self._common, **self._entries}
            return tuple(
                entry.spec for name, entry in entries.items()
                if self._permitted is None or name in self._permitted
            )

    def register(self, values: Sequence[ToolSpec | Callable]) -> Callable[[], None]:
        """原子注册一组工具，返回按注册身份撤销的句柄。例如 remove = scope.register([echo])。"""
        specs = tuple(tool_spec(value) for value in values)
        with self._lock:
            pending: dict[str, _Entry] = {}
            occupied = {**self._common, **self._entries}
            ids = {entry.spec.id for entry in occupied.values()}
            for spec in specs:
                existing = pending.get(spec.name) or occupied.get(spec.name)
                if existing is not None:
                    if spec.name not in self._common and existing.spec == spec:
                        continue
                    raise ValueError('Duplicate tool name: ' + spec.name)
                if spec.id in ids:
                    raise ValueError('Duplicate tool ID: ' + spec.id)
                pending[spec.name] = _Entry(spec, spec)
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
                for spec in previous:
                    entry = self._entries.get(spec.name)
                    if entry is not None and entry.owner is spec:
                        del self._entries[spec.name]
                self.register(current)
                for spec in current:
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

    def restrict(self, allowed: Collection[str], transform: Callable | None = None) -> None:
        """收紧此作用域的选择。例如 scope.restrict({'skill'}) 不修改公共表。"""
        with self._lock:
            selected = frozenset(allowed)
            if self._permitted is not None:
                selected &= self._permitted
            if transform:
                replacements = {
                    name: entry.transformed(transform)
                    for name, entry in {**self._common, **self._entries}.items()
                    if name in selected
                }
                self._entries.update(replacements)
            self._permitted = selected


class ToolRegistry(ToolNamespace):
    """宿主唯一的公共表。例如 registry = ToolRegistry()，发布后用 fork() 打开会话视图。"""

    def __init__(self) -> None:
        """建立公共注册范围。宿主完成装配后，Worker 只读公共表。"""
        super().__init__({})

    def fork(self) -> ToolNamespace:
        """引用公共定义且只存储会话增量。例如 scope = registry.fork()。"""
        return ToolNamespace(self._entries)
