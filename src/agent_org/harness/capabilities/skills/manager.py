'''共享技能索引，按完整 ID 加载正文和资源位置。'''
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from types import MappingProxyType

from ..domain import CapabilityDomain
from ..sources import DirectoryEntry, plugin_file
from ..tools.contracts import SkillSpec
from .loader import directory_skills


class SkillManager:
    '''每个 domain 只创建一次。登记完整名称，按需读文件，不保存对话状态。

    例如 manager = SkillManager(domain)，manager.index(root) 返回本次索引的名称。
    '''

    def __init__(self, domain: CapabilityDomain) -> None:
        domain.claim('skills')
        self._entries: dict[str, DirectoryEntry | SkillSpec] = {}
        self.entries: Mapping[str, DirectoryEntry | SkillSpec] = MappingProxyType(self._entries)

    def index(
        self, root: Path, plugin_id: str | None = None,
    ) -> tuple[str, ...]:
        '''扫描 root 下的直接子目录。可选 plugin_id 默认为独立技能。

        例如 index(folder, 'office') 返回带 office/ 前缀的完整名称。重名拒绝整组。
        '''
        entries = tuple(directory_skills(root, plugin_id=plugin_id))
        self.register(entries)
        return tuple(item.id for item in entries)

    def register(self, entries: Iterable[DirectoryEntry | SkillSpec]) -> Callable[[], None]:
        '''登记 entries，返回只撤回本次记录的句柄。例如 undo = register([guide])。'''
        pending: dict[str, DirectoryEntry | SkillSpec] = {}
        for entry in entries:
            if entry.id in pending or entry.id in self._entries:
                raise ValueError('Duplicate Skill ID: ' + entry.id)
            pending[entry.id] = entry
        self._entries.update(pending)

        def remove() -> None:
            for key, value in pending.items():
                if self._entries.get(key) is value:
                    del self._entries[key]

        return remove

    @staticmethod
    def path(entry: DirectoryEntry | SkillSpec) -> Path:
        '''核对 entry 的目录归属。例如 path(file) 返回绝对路径，内存条目没有路径。'''
        if isinstance(entry, SkillSpec):
            raise ValueError('Installed plugin Skill is supplied as content, not a host path')
        if entry.skill is None:
            raise ValueError(f'Plugin has no Skill file: {entry.id}')
        return plugin_file(entry.root, entry.skill)

    def read(self, entry: DirectoryEntry | SkillSpec) -> tuple[str, Path | None]:
        '''按需读取 entry。例如 read(guide) 返回正文和可选路径，空正文会被拒绝。'''
        if isinstance(entry, SkillSpec):
            return entry.content, None
        path = self.path(entry)
        content = path.read_bytes().decode('utf-8')
        if not content.strip():
            raise ValueError('INVALID_PLUGIN_SKILL')
        return content, path

    def revoke(self, ids: tuple[str, ...]) -> None:
        '''撤销本次装配发现的 ids。例如 revoke(('office/quote',)) 收回该条目。'''
        for name in ids:
            self._entries.pop(name, None)

    def close(self) -> None:
        '''释放全部索引。例如 manager.close() 后 entries 为空。'''
        self._entries.clear()
