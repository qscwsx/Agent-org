'''定义宿主选择的沙箱绑定、单次操作策略、审批请求和结构化错误。'''
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from threading import Event
from types import MappingProxyType
from typing import Literal, Protocol


class PermissionProfile(StrEnum):
    '''Windows 文件权限模式。例如 PermissionProfile.READ_ONLY 用于只读复核。'''

    READ_ONLY = 'read-only'
    WORKSPACE_WRITE = 'workspace-write'
    FULL_ACCESS = 'full-access'


Decision = Literal['allow', 'deny', 'ask']
ApprovalDecision = Literal['approve_once', 'reject', 'cancelled', 'unavailable']
OPERATIONS = ('fs.read', 'fs.write', 'command.run', 'command.input', 'command.control')


class SandboxError(RuntimeError):
    '''可安全返回调用者的失败。例如 SandboxError('SESSION_PAUSED', '会话已暂停')。'''

    def __init__(self, code: str, message: str) -> None:
        '''保存机器可读原因。例如 error.code 可用于选择是否重新读取文件。'''
        super().__init__(message)
        self.code: str = code

    def result(self) -> dict[str, object]:
        '''生成工具拒绝回执。例如 error.result()['success'] 为 False。'''
        return {'success': False, 'error': {'code': self.code, 'message': str(self)}}


@dataclass(frozen=True)
class SessionBinding:
    '''宿主显式选择的身份和授权。例如 SessionBinding('采购', '报价', '复核',
    root, PermissionProfile.READ_ONLY, operations={'fs.read': 'allow'})。
    '''

    project_id: str
    task_id: str
    agent_id: str
    workspace: Path
    profile_id: PermissionProfile
    operations: Mapping[str, Decision] = field(default_factory=dict)
    cwd: Path | None = None
    backend_id: str = 'windows-native'
    powershell: Literal['7', '5.1'] = '7'

    def __post_init__(self) -> None:
        '''冻结宿主授权并固定绝对目录。例如后续修改输入字典不会改变已有绑定。'''
        if not all(isinstance(s, str) and s.strip() for s in (
            self.project_id, self.task_id, self.agent_id,
        )):
            raise ValueError('项目、事项与 Agent 身份必须非空')
        operations = dict(self.operations)
        if (set(operations) - set(OPERATIONS)
                or set(operations.values()) - {'allow', 'ask', 'deny'}):
            raise ValueError('不支持的沙箱操作或策略')
        if self.powershell not in ('7', '5.1'):
            raise ValueError('PowerShell 版本须为 7 或 5.1')
        workspace = Path(self.workspace)
        if not workspace.is_absolute():
            raise ValueError('受管工作区必须是宿主指定的绝对路径')
        if '..' in workspace.parts:
            raise ValueError('受管工作区不能含有父目录跳转')
        object.__setattr__(self, 'workspace', workspace)
        object.__setattr__(self, 'cwd', workspace / self.cwd if self.cwd else workspace)
        object.__setattr__(self, 'operations', MappingProxyType(operations))
        object.__setattr__(self, 'profile_id', PermissionProfile(self.profile_id))

    def document(self) -> dict[str, object]:
        '''序列化可信绑定。例如 SessionBinding(**binding.document()) 可重新核实同一代次。'''
        return {
            'project_id': self.project_id, 'task_id': self.task_id, 'agent_id': self.agent_id,
            'workspace': str(self.workspace), 'cwd': str(self.cwd), 'profile_id': self.profile_id,
            'backend_id': self.backend_id, 'powershell': self.powershell,
            'operations': dict(self.operations),
        }


class PermissionPolicy:
    '''由同一绑定计算描述及实际准入。例如 PermissionPolicy(binding).check('fs.write')。'''

    def __init__(self, binding: SessionBinding) -> None:
        '''冻结所有操作的有效策略。例如只读绑定的 fs.write 始终返回 deny。'''
        grants: dict[str, Decision] = dict.fromkeys(OPERATIONS, 'deny')
        grants.update(binding.operations)
        if binding.profile_id == PermissionProfile.READ_ONLY:
            grants['fs.write'] = 'deny'
        if grants['command.run'] == 'deny':
            grants['command.control'] = grants['command.input'] = 'deny'
        else:
            grants['command.control'] = binding.operations.get('command.control', 'allow')
            grants['command.input'] = binding.operations.get('command.input', grants['command.run'])
        self.operations: Mapping[str, Decision] = MappingProxyType(grants)

    def check(self, operation: str) -> Decision:
        '''返回 allow、deny 或 ask。例如未知操作收到 UNSUPPORTED_CAPABILITY。'''
        if operation not in self.operations:
            raise SandboxError('UNSUPPORTED_CAPABILITY', '该会话没有此操作处理器')
        return self.operations[operation]


@dataclass(frozen=True)
class Operation:
    '''可信审批展示及执行共用的一次请求。例如 request.command 是待运行的完整原始脚本。'''

    project_id: str
    task_id: str
    agent_id: str
    session_id: str
    generation: int
    call_id: str
    operation: str
    profile_id: PermissionProfile
    cwd: Path
    purpose: str
    target: str | None = None
    command: str | None = None
    executable: Path | None = None
    read_set: tuple[str, ...] | None = None
    write_set: tuple[str, ...] | None = None
    target_key: str | None = None
    interaction_id: str | None = None
    stdin: str | None = field(default=None, repr=False)
    # 旧宿主仍可用原位置参数重建记录；沙箱发出的新审批均填写具体动作。
    action: str = field(default='', kw_only=True)


class ApprovalPort(Protocol):
    '''宿主提供的一次性审批通道。例如 manager 构造时传入 approval=desktop。'''

    def decide(self, request: Operation, cancel: Event) -> ApprovalDecision:
        '''等待该请求的答复，观察取消信号。例如用户同意本次操作时返回 approve_once。'''
        ...
