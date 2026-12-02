"""Atomic registrations and exact ownership of their removal."""
from dataclasses import dataclass
from threading import RLock

from .contracts import ToolSpec, tool_spec


@dataclass
class _Entry:
    spec: ToolSpec


class ToolRegistry:
    def __init__(self):
        self._entries = {}
        self._lock = RLock()

    def specs(self):
        with self._lock:
            return tuple(entry.spec for entry in self._entries.values())

    def register(self, values):
        """Commit all tools or none; the disposer removes only these entries."""
        specs = tuple(tool_spec(value) for value in values)
        with self._lock:
            pending = {}
            ids = {entry.spec.id: name for name, entry in self._entries.items()}
            for spec in specs:
                existing = pending.get(spec.name) or self._entries.get(spec.name)
                if existing is not None:
                    if existing.spec == spec:
                        continue
                    raise ValueError('Duplicate tool name: ' + spec.name)
                if spec.id in ids:
                    raise ValueError('Duplicate tool ID: ' + spec.id)
                pending[spec.name] = _Entry(spec)
                ids[spec.id] = spec.name
            self._entries.update(pending)

        def dispose():
            with self._lock:
                for name, entry in pending.items():
                    if self._entries.get(name) is entry:
                        del self._entries[name]
        return dispose

    def restrict(self, allowed, transform=None):
        """Restrict an unpublished registry without changing registration ownership."""
        allowed = set(allowed)
        with self._lock:
            selected = {name: entry for name, entry in self._entries.items() if name in allowed}
            replacements = {name: entry.spec.with_function(transform(entry.spec.function))
                            if transform else entry.spec for name, entry in selected.items()}
            for name, entry in selected.items():
                entry.spec = replacements[name]
            self._entries = selected
