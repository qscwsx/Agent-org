'''供同一会话的目录筛选和技能读取共用的权限数据。'''

from collections.abc import Mapping
from dataclasses import dataclass, field

from .capabilities.plugins.manager import PluginRecord


@dataclass
class PluginAccess:
    """对话内只共享成员归属及开关数据，不保存运行时或对端服务。"""

    entries: Mapping[str, PluginRecord]
    allowed_plugins: frozenset[str] | None
    allowed_skills: frozenset[str] | None
    enabled: dict[str, bool] = field(default_factory=dict)

    def allows(self, key: str) -> bool:
        """按插件 ID 核对授权与开关。例如 allows('office')。"""
        return (self.allowed_plugins is None or key in self.allowed_plugins) and self.enabled.get(
            key, True
        )

    def permits_skill(self, identifier: str) -> bool:
        """按登记归属核对 identifier。例如 permits_skill('office/quote')。"""
        owners = [key for key, row in self.entries.items() if identifier in row.skill_ids]
        if owners:
            return all(self.allows(key) for key in owners)
        return self.allowed_skills is None or identifier in self.allowed_skills
