'''公开能力协调入口。导入单个工具模块时不装配其他管理组件。'''

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .manager import CapabilityManager

__all__ = ['CapabilityManager']


def __getattr__(name: str) -> type:
    '''按需解析公开名称。例如 from agent_org.harness.capabilities import CapabilityManager。'''
    if name == 'CapabilityManager':
        from .manager import CapabilityManager

        return CapabilityManager
    raise AttributeError(name)
