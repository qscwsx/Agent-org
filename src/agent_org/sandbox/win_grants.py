'''按打开的对象逐项生成、核验及撤销工作区的 DACL 增量与强制完整性标签。'''
from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path

import pywintypes
import win32con
import win32file
import win32security as security
import winnt

from .files import SandboxFileError
from .win_handles import READ_ATTRIBUTES, attributes, file_identity, named_handle, pinned_directory

# 下面是 Windows 指定的权限位与 ACE 格式，与运行时调优无关。
_MODIFY: int = (win32file.FILE_GENERIC_READ | win32file.FILE_GENERIC_WRITE
                | winnt.FILE_EXECUTE | win32con.DELETE)
_INFO: int = security.DACL_SECURITY_INFORMATION | security.LABEL_SECURITY_INFORMATION
_READ_SD: int = READ_ATTRIBUTES | win32con.READ_CONTROL
_WRITE_SD: int = _READ_SD | win32con.WRITE_DAC | win32con.WRITE_OWNER
_INHERITED: int = security.INHERITED_ACE


def walk_objects(root: Path, *, writable: bool) -> Iterator[tuple[Path, pywintypes.HANDLE, bool]]:
    '''按实际句柄遍历专用目录；写描述符时禁止同时打开的写/删除句柄。'''
    with pinned_directory(root.parent):
        def visit(path: Path) -> Iterator[tuple[Path, pywintypes.HANDLE, bool]]:
            '''保持父句柄直至所有后代处理完，重解析点与硬链接立即报错。'''
            with ExitStack() as stack:
                handle = named_handle(path, _WRITE_SD if writable else _READ_SD)
                stack.callback(handle.Close)
                directory = bool(attributes(handle) & win32con.FILE_ATTRIBUTE_DIRECTORY)
                yield path, handle, directory
                if directory:
                    for child in path.iterdir():
                        yield from visit(child)

        yield from visit(root)


def descriptor(handle: pywintypes.HANDLE) -> str:
    '''以 SDDL 保存 DACL 与 MIC 及保护状态。示例：descriptor(root_handle)。'''
    # GetSecurityInfo 会按当前父目录推算继承标记，父目录处理中读到的值会漂移。
    # 内核对象接口读取该句柄的原始描述符，适合持久意图与回滚逐项比对。
    sd = security.GetKernelObjectSecurity(handle, _INFO)
    if sd.GetSecurityDescriptorDacl() is None:
        raise SandboxFileError('SECURITY_DESCRIPTOR_UNSUPPORTED', '不能接管空 DACL 的目录或文件。')
    value = security.ConvertSecurityDescriptorToStringSecurityDescriptor(sd, 1, _INFO)
    # S: 的空/NULL 与缺少强制标签均对应系统默认 Medium。仅查询 LABEL，
    # 不读取或改写系统审计项。
    if value.endswith('S:NO_ACCESS_CONTROL'):
        return value.removesuffix('S:NO_ACCESS_CONTROL')
    return value.removesuffix('S:')


def _parts(sddl: str) -> tuple[str, list[str], str]:
    '''拆分普通文件 ACE 与标签。复杂条件 ACE 需要专门的往返验证才可支持。'''
    dacl, sep, label = sddl.partition('S:')
    flags, _, rules = dacl.partition('(')
    entries: list[str] = []
    if rules:
        if '(' in rules.replace(')(', '') or not rules.endswith(')'):
            raise SandboxFileError('SECURITY_DESCRIPTOR_UNSUPPORTED', '目录使用了复杂条件 ACE。')
        entries = ['(' + item + ')' for item in rules[:-1].split(')(')]
    return flags, entries, sep + label


def _rules(sid: str, directory: bool, inherited: bool) -> tuple[str | None, str]:
    '''构造能力修改项与仅向子目录继承的删除保护项。'''
    origin = 'ID' if inherited else ''
    inherit = 'OICI' if directory else ''
    deny = f'(D;CI{origin};DT;;;WD)' if directory else None
    return deny, f'(A;{inherit}{origin};0x{_MODIFY:x};;;{sid})'


def _canonical(sddl: str) -> str:
    '''交给 Windows 解析并重新输出，避免按掩码别名比较出虚假的差异。'''
    sd = security.ConvertStringSecurityDescriptorToSecurityDescriptor(sddl, 1)
    return security.ConvertSecurityDescriptorToStringSecurityDescriptor(sd, 1, _INFO)


def desired(original: str, sid: str, directory: bool, is_root: bool) -> str:
    '''基于现状计算增量。受保护的子文件保留其单独的 DACL 或显式更高的 MIC。'''
    flags, entries, label = _parts(original)
    deny, allow = _rules(sid, directory, not is_root)
    sd = security.ConvertStringSecurityDescriptorToSecurityDescriptor(original, 1)
    control = sd.GetSecurityDescriptorControl()[0]
    # 显式或受保护的子目录仍需要父目录删除保护；不能核实的情况拒绝绑定。
    if is_root or not control & security.SE_DACL_PROTECTED:
        if allow not in entries:
            boundary = next((i for i, ace in enumerate(entries)
                             if 'ID' in ace.split(';')[1]), len(entries))
            entries.insert(boundary, allow)
        if deny is not None and deny not in entries:
            entries.insert(0, deny)
    elif directory and deny not in entries:
        raise SandboxFileError('SECURITY_DESCRIPTOR_UNSUPPORTED', '受保护的子目录缺少删除保护。')
    acl = sd.GetSecurityDescriptorSacl()
    # 显式较高的完整性策略由文件所有者设置，不能因准备父目录而将它降级。
    keep_private = not is_root and control & security.SE_DACL_PROTECTED
    if not keep_private and (not label or acl is None or not acl.GetAceCount() or is_root):
        inherit = 'OICI' if directory else ''
        origin = '' if is_root else 'ID'
        previous_mask = 0
        if acl and acl.GetAceCount():
            if acl.GetAceCount() != 1:
                raise SandboxFileError('SECURITY_DESCRIPTOR_UNSUPPORTED', '不支持多个完整性标签。')
            previous_mask = acl.GetAce(0)[1]
        mask = previous_mask | security.SYSTEM_MANDATORY_LABEL_NO_WRITE_UP
        label = f'S:(ML;{inherit}{origin};0x{mask:x};;;LW)'
    return _canonical(flags + ''.join(entries) + label)


def set_descriptor(handle: pywintypes.HANDLE, value: str) -> None:
    '''只修改已验证句柄上的权限，避免逐名递归传播到未验证的对象。'''
    sd = security.ConvertStringSecurityDescriptorToSecurityDescriptor(value, 1)
    control = sd.GetSecurityDescriptorControl()[0]
    # NtSetSecurityObject 在输入同时含 AI 与 AR 时才在磁盘上保留 AI。
    # 此句柄级接口不调用通过名字递归传播的 SetSecurityInfo。
    for inherited, request in ((winnt.SE_DACL_AUTO_INHERITED, winnt.SE_DACL_AUTO_INHERIT_REQ),
                               (winnt.SE_SACL_AUTO_INHERITED, winnt.SE_SACL_AUTO_INHERIT_REQ)):
        if control & inherited:
            sd.SetSecurityDescriptorControl(request, request)
    security.SetKernelObjectSecurity(handle, _INFO, sd)


def restored_new(current: str, parent_original: str, sid: str, directory: bool) -> str:
    '''处理授权生效后继承规则的新文件；仅移除本工作区可归因的继承项。'''
    flags, entries, label = _parts(current)
    _, parent_entries, parent_label = _parts(parent_original)
    deny, allow = _rules(sid, directory, inherited=True)
    if allow not in entries:
        # 已删除、替换或给定独立保护的目标可能从未继承这个能力。
        return current
    entries.remove(allow)
    if deny in entries and not any(ace.startswith('(D;') and ';DT;;;WD)' in ace
                                   for ace in parent_entries):
        entries.remove(deny)
    sd = security.ConvertStringSecurityDescriptorToSecurityDescriptor(current, 1)
    acl = sd.GetSecurityDescriptorSacl()
    if acl and acl.GetAceCount() == 1:
        (kind, ace_flags), mask, il = acl.GetAce(0)
        if (ace_flags & _INHERITED and security.ConvertSidToStringSid(il) == 'S-1-16-4096'
                and mask == security.SYSTEM_MANDATORY_LABEL_NO_WRITE_UP):
            parent = security.ConvertStringSecurityDescriptorToSecurityDescriptor(parent_original, 1)
            old_acl = parent.GetSecurityDescriptorSacl()
            if old_acl is None or not old_acl.GetAceCount():
                label = ''
            elif old_acl.GetAceCount() == 1 and parent_label:
                _, old_mask, old_il = old_acl.GetAce(0)
                inheritance = 'OICIID' if directory else 'ID'
                old_sid = security.ConvertSidToStringSid(old_il)
                label = f'S:(ML;{inheritance};0x{old_mask:x};;;{old_sid})'
    return _canonical(flags + ''.join(entries) + label)


def verify_read_only(value: str, logon_sid: str) -> None:
    '''核验磁盘现状或准备写入的 SDDL，拒绝可能使只读令牌取得写入的 Low 授权。'''
    sd = security.ConvertStringSecurityDescriptorToSecurityDescriptor(value, 1)
    acl = sd.GetSecurityDescriptorSacl()
    if acl is None or not acl.GetAceCount():
        # 未标记的 NTFS 对象属于 Medium，受 Low 令牌的强制禁止向上写约束。
        return
    if acl.GetAceCount() != 1:
        raise SandboxFileError('SECURITY_DESCRIPTOR_UNSUPPORTED', '无法核验完整性策略。')
    _, mask, il = acl.GetAce(0)
    rid = int(security.ConvertSidToStringSid(il).rsplit('-', 1)[1])
    if rid > 4096 and mask & security.SYSTEM_MANDATORY_LABEL_NO_WRITE_UP:
        return
    dacl = sd.GetSecurityDescriptorDacl()
    if dacl is None:
        raise SandboxFileError('PERMISSION_DENIED', 'Low 对象的 DACL 没有限制写入。')
    # 对复杂或条件允许项保守拒绝。继承模板也要核对，因为子进程可直接创建文件。
    dangerous = (winnt.FILE_WRITE_DATA | winnt.FILE_APPEND_DATA | winnt.FILE_WRITE_ATTRIBUTES
                 | winnt.FILE_WRITE_EA | winnt.FILE_DELETE_CHILD | win32con.DELETE
                 | win32con.WRITE_DAC | win32con.WRITE_OWNER | win32con.GENERIC_WRITE
                 | win32con.GENERIC_ALL)
    for index in range(dacl.GetAceCount()):
        ace = dacl.GetAce(index)
        if ace[0][0] not in (security.ACCESS_ALLOWED_ACE_TYPE, security.ACCESS_DENIED_ACE_TYPE):
            raise SandboxFileError('SECURITY_DESCRIPTOR_UNSUPPORTED', '无法核实目录的条件 ACE。')
        if (ace[0][0] == security.ACCESS_ALLOWED_ACE_TYPE and ace[1] & dangerous
                and security.ConvertSidToStringSid(ace[2]) in ('S-1-1-0', logon_sid)):
            raise SandboxFileError('PERMISSION_DENIED', '工作区向受限令牌的公共身份授予写权限。')
