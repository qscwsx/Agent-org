'''在会话令牌下读取文件；用 NTFS 事务原子发布内容并保留目标自身的安全描述符。'''
from __future__ import annotations

import ctypes
import os
from contextlib import closing
from ctypes import wintypes
from pathlib import Path

import pywintypes
import win32con
import win32file
import win32security
import winnt

from .files import FileChange, FileRead, SandboxFileError
from .win_handles import (
    OPEN_FLAGS, READ_ATTRIBUTES, attributes, file_identity, final_name, local_path,
    named_handle, native_error, pinned_directory, require_local_ntfs, version,
)
from .windows_security import SecurityContext, impersonate


_kernel = ctypes.WinDLL('kernel32', use_last_error=True)
_ktm = ctypes.WinDLL('ktmw32', use_last_error=True)
_create_transaction = _ktm.CreateTransaction
_create_transaction.argtypes = [
    wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.LPWSTR,
]
_create_transaction.restype = wintypes.HANDLE
_commit = _ktm.CommitTransaction
_commit.argtypes = [wintypes.HANDLE]
_commit.restype = wintypes.BOOL
_transacted_file = _kernel.CreateFileTransactedW
_transacted_file.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
    wintypes.DWORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.LPVOID, wintypes.LPVOID,
]
_transacted_file.restype = wintypes.HANDLE
_INVALID: int = ctypes.c_void_p(-1).value


def _handle(value: int) -> pywintypes.HANDLE:
    '''接管有效 Win32 句柄，例如 _handle(CreateTransaction(...))。'''
    if value == _INVALID or not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return pywintypes.HANDLE(value)


def _key(path: Path, parent: pywintypes.HANDLE) -> str:
    '''同名父目录被替换后，旧观测、审批和等待提交的请求均指向不同键。'''
    return os.path.normcase(str(path)) + '|' + file_identity(parent)


def probe_write(context: SecurityContext) -> None:
    '''核实工作区的实际卷、事务服务及会话令牌下的目录句柄，例如绑定许可写入时调用。'''
    try:
        with pinned_directory(context.workspace, root=context.workspace,
                              root_id=context.workspace_id) as root:
            require_local_ntfs(root, transactional=True)
            with closing(_handle(_create_transaction(None, None, 0, 0, 0, 0, None))) as transaction:
                with impersonate(context):
                    value = _transacted_file(str(context.workspace), READ_ATTRIBUTES,
                                             win32con.FILE_SHARE_READ, None, win32con.OPEN_EXISTING,
                                             OPEN_FLAGS, None, int(transaction), None, None)
                with closing(_handle(value)) as handle:
                    if file_identity(handle) != context.workspace_id:
                        raise SandboxFileError('TARGET_CHANGED', '工作区的事务句柄身份不匹配。')
    except (OSError, pywintypes.error) as exc:
        raise native_error(exc) from exc


def target_key(context: SecurityContext, path: Path | str) -> str:
    '''以实际文件或已固定的父目录生成键，文件消失只代表此次打开不存在。'''
    resolved = local_path(context.workspace, path)
    try:
        with pinned_directory(resolved.parent) as parent, impersonate(context):
            try:
                handle = named_handle(resolved, READ_ATTRIBUTES)
            except pywintypes.error as exc:
                if exc.winerror == 2:
                    return _key(final_name(parent) / resolved.name, parent)
                raise
            with closing(handle):
                attributes(handle)
                return _key(final_name(handle), parent)
    except (OSError, pywintypes.error) as exc:
        raise native_error(exc) from exc


def read_file(
    context: SecurityContext, path: Path | str, maximum: int | None, offset: int,
) -> FileRead:
    '''在同一句柄上确定读取范围、内容和对应版本，字节游标从零起。'''
    if type(offset) is not int or offset < 0 or (
        maximum is not None and (type(maximum) is not int or maximum < 0)
    ):
        raise SandboxFileError('INVALID_ARGUMENT', '字节偏移和上限必须是非负整数。')
    resolved = local_path(context.workspace, path)
    try:
        with pinned_directory(resolved.parent) as parent, impersonate(context):
            try:
                handle = win32file.CreateFile(str(resolved), win32con.GENERIC_READ,
                                              win32con.FILE_SHARE_READ, None, win32con.OPEN_EXISTING,
                                              win32con.FILE_ATTRIBUTE_NORMAL, None)
            except pywintypes.error as exc:
                if exc.winerror != 2:
                    raise
                key = _key(final_name(parent) / resolved.name, parent)
                return FileRead(key, None, None, True, 0, offset)
            with closing(handle):
                real = final_name(handle)
                if real.parent != final_name(parent):
                    raise SandboxFileError('UNSUPPORTED_LINK_TARGET', '不支持跨目录的重解析目标。')
                key = _key(real, parent)
                size = win32file.GetFileSize(handle)
                count = max(0, size - offset)
                if maximum is not None:
                    count = min(count, maximum)
                win32file.SetFilePointer(handle, offset, win32con.FILE_BEGIN)
                data = win32file.ReadFile(handle, count)[1] if count else b''
                return FileRead(key, data, version(handle), offset == 0 and len(data) == size,
                                size, offset)
    except (OSError, pywintypes.error) as exc:
        raise native_error(exc) from exc


def _protection(handle: pywintypes.HANDLE) -> str:
    '''核对所有者、组、DACL、保护控制位和 MIC 标签。'''
    flags = (win32security.OWNER_SECURITY_INFORMATION | win32security.GROUP_SECURITY_INFORMATION
             | win32security.DACL_SECURITY_INFORMATION | win32security.LABEL_SECURITY_INFORMATION)
    sd = win32security.GetSecurityInfo(handle, win32security.SE_FILE_OBJECT, flags)
    return win32security.ConvertSecurityDescriptorToStringSecurityDescriptor(sd, 1, flags)


def publish(
    context: SecurityContext, path: Path | str, key: str, data: bytes, expected: str | None,
) -> FileChange:
    '''在固定的真实父目录内，用 TxF 的隔离文件视图更新内容，成功后重新核实。'''
    target = local_path(context.workspace, path)
    if context.profile == 'read-only':
        raise SandboxFileError('PERMISSION_DENIED', '只读会话禁止写入。')
    if context.profile == 'workspace-write' and (
        not target.is_relative_to(context.workspace) or target == context.workspace
    ):
        raise SandboxFileError('TARGET_OUTSIDE_WORKSPACE', '目标超出该会话可写工作区。')
    committed = False
    try:
        # 事务写者排斥其它文件及硬链接变更。TxF 不可用时整个发布失败。
        # 事务私有视图等同于被隔离的暂存内容，现有对象的所有者、DACL、MIC、
        # 审计项及备用流均留在该对象上，无需用父目录的安全描述符重建文件。
        with closing(_handle(_create_transaction(None, None, 0, 0, 0, 0, None))) as transaction:
            with pinned_directory(
                target.parent, access=READ_ATTRIBUTES | winnt.FILE_ADD_FILE,
                root=context.workspace, root_id=context.workspace_id,
                final_identity=impersonate(context),
            ) as parent, impersonate(context):
                require_local_ntfs(parent, transactional=True)
                required = win32con.GENERIC_WRITE | READ_ATTRIBUTES | win32con.READ_CONTROL
                if expected is not None:
                    required |= win32con.DELETE
                h = _transacted_file(str(target), required, win32con.FILE_SHARE_READ, None,
                                     win32con.CREATE_NEW if expected is None else win32con.OPEN_EXISTING,
                                     OPEN_FLAGS, None, int(transaction), None, None)
                with closing(_handle(h)) as handle:
                    attr = attributes(handle)
                    if attr & win32con.FILE_ATTRIBUTE_DIRECTORY:
                        raise SandboxFileError('TARGET_CHANGED', '目标不是普通文件。')
                    actual = final_name(handle)
                    if _key(actual, parent) != key or actual.parent != final_name(parent):
                        raise SandboxFileError('TARGET_CHANGED', '实际写入目标发生变化。')
                    if expected is not None and version(handle) != expected:
                        raise SandboxFileError('STALE_VERSION', '文件已变化，请先完整重读。')
                    security = _protection(handle)
                    identity = file_identity(handle)
                    if data:
                        _, written = win32file.WriteFile(handle, data)
                        if written != len(data):
                            raise SandboxFileError('WRITE_FAILED', '写入事务暂存内容不完整。')
                    win32file.SetEndOfFile(handle)
                    win32file.FlushFileBuffers(handle)
                if not _commit(int(transaction)):
                    # 避免把无法归因的提交失败误报成原文件未变。
                    raise SandboxFileError('WRITE_STATE_UNKNOWN', 'Windows 未确认文件事务提交。')
                committed = True
                with closing(named_handle(target, win32con.GENERIC_READ)) as result:
                    attributes(result)
                    if (file_identity(result) != identity or _protection(result) != security
                            or win32file.GetFileSize(result) != len(data)):
                        raise SandboxFileError('WRITE_STATE_UNKNOWN', '发布后无法核实原对象及保护。')
                    if data and win32file.ReadFile(result, len(data))[1] != data:
                        raise SandboxFileError('WRITE_STATE_UNKNOWN', '提交后的内容已被其他写者改动。')
                    return FileChange(key, version(result))
    except (OSError, pywintypes.error) as exc:
        if committed:
            raise SandboxFileError('WRITE_STATE_UNKNOWN', '发布后的文件状态暂时无法核实。') from exc
        if expected is not None and getattr(exc, 'winerror', None) in (2, 3):
            raise SandboxFileError('STALE_VERSION', '旧目标已不存在，请重读。') from exc
        raise native_error(exc) from exc
