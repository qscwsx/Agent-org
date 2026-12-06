'''Windows 沙箱的可信宿主入口。例如从本包导入 SandboxManager 和 SessionBinding。'''
from .contracts import ApprovalPort, Operation, PermissionProfile, SandboxError, SessionBinding
from .manager import SandboxManager
from .session import SandboxSession

__all__ = [
    'ApprovalPort', 'Operation', 'PermissionProfile', 'SandboxError',
    'SandboxManager', 'SandboxSession', 'SessionBinding',
]
