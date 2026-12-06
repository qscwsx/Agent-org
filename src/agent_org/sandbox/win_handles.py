'''以不跟随重解析点的句柄固定本地目录链，并读取 NTFS 对象身份与高精度版本。'''
from __future__ import annotations

import ctypes
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from ctypes import wintypes
from pathlib import Path, PureWindowsPath

import pywintypes
import win32con
import win32file
import winnt

from .files import SandboxFileError


OPEN_FLAGS: int = win32con.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT
READ_ATTRIBUTES: int = winnt.FILE_READ_ATTRIBUTES
SHARE_ALL: int = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE


class _BasicInfo(ctypes.Structure):
    '''FILE_BASIC_INFO 的 Win32 内存布局，保留 100 纳秒时间精度。'''

    _fields_ = [
        ('creation', ctypes.c_int64),
        ('access', ctypes.c_int64),
        ('write', ctypes.c_int64),
        ('change', ctypes.c_int64),
        ('attributes', wintypes.DWORD),
    ]


_basic = ctypes.WinDLL('kernel32', use_last_error=True).GetFileInformationByHandleEx
_basic.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
_basic.restype = wintypes.BOOL
_volume = ctypes.WinDLL('kernel32', use_last_error=True).GetVolumeInformationByHandleW
_volume.argtypes = [
    wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD, wintypes.LPDWORD,
    wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD,
]
_volume.restype = wintypes.BOOL


def local_path(base: Path, value: Path | str) -> Path:
    '''只接受普通本地盘符路径。例如 local_path(Path("D:/任务"), "材料.txt")。'''
    text = str(value)
    path = PureWindowsPath(text)
    if (not text or '\x00' in text or text.startswith(('\\\\', '//'))
            or bool(path.drive) != bool(path.root)):
        raise SandboxFileError('UNSUPPORTED_PATH', '需要本地普通文件路径。')
    for part in path.parts[1 if path.anchor else 0:]:
        if part == '..':
            continue
        if (part.endswith((' ', '.')) or PureWindowsPath(part).is_reserved()
                or any(ch in '<>:"|?*' or ord(ch) < 32 for ch in part)):
            raise SandboxFileError('UNSUPPORTED_PATH', '不支持设备名、备用数据流或特殊文件名。')
    import os
    resolved = Path(os.path.normpath(base / path))
    if not resolved.is_absolute() or len(resolved.drive) != 2:
        raise SandboxFileError('UNSUPPORTED_PATH', '需要绝对本地盘符。')
    return resolved


def named_handle(path: Path, access: int, share: int = win32con.FILE_SHARE_READ) -> pywintypes.HANDLE:
    '''打开最终路径项本身。示例：named_handle(root, READ_ATTRIBUTES)。'''
    return win32file.CreateFile(str(path), access, share, None, win32con.OPEN_EXISTING,
                                OPEN_FLAGS, None)


def file_identity(handle: pywintypes.HANDLE) -> str:
    '''用卷序列号及文件 ID 标识当前物理对象。'''
    info = win32file.GetFileInformationByHandle(handle)
    return f'{info[4] & 0xffffffff:x}:{info[8] & 0xffffffff:x}:{info[9] & 0xffffffff:x}'


def open_identity(volume: pywintypes.HANDLE, identity: str) -> pywintypes.HANDLE:
    '''按此前由 Windows 返回的卷内编号再打开对象。示例：用于核实移动或删除。'''
    _, high, low = identity.split(':')
    file_id = (int(high, 16) << 32) | int(low, 16)
    return win32file.OpenFileById(volume, file_id, READ_ATTRIBUTES, SHARE_ALL, OPEN_FLAGS)


def attributes(handle: pywintypes.HANDLE, *, reject_links: bool = True) -> int:
    '''检查对象类型；写入与授权操作还会拒绝具有多个名字的文件。'''
    info = win32file.GetFileInformationByHandle(handle)
    attr = info[0]
    if attr & win32con.FILE_ATTRIBUTE_REPARSE_POINT or (reject_links and info[7] > 1):
        raise SandboxFileError('UNSUPPORTED_LINK_TARGET', '目标含重解析点或多个硬链接。')
    return attr


def final_name(handle: pywintypes.HANDLE) -> Path:
    '''返回已经打开的真实对象名称，明确拒绝设备及网络命名空间。'''
    name = win32file.GetFinalPathNameByHandle(handle, 0)
    if not name.startswith('\\\\?\\') or len(name) < 7 or name[5:7] != ':\\':
        raise SandboxFileError('UNSUPPORTED_PATH', '无法确定普通本地路径。')
    return Path(name[4:])


def require_local_ntfs(handle: pywintypes.HANDLE, *, transactional: bool = False) -> None:
    '''对已开的对象核实本地 NTFS 与持久 ACL，不能把 FAT 的空标签解释为 Medium。'''
    name = ctypes.create_unicode_buffer(wintypes.MAX_PATH + 1)
    flags = wintypes.DWORD()
    if not _volume(int(handle), None, 0, None, None, ctypes.byref(flags), name, len(name)):
        raise ctypes.WinError(ctypes.get_last_error())
    if (name.value != 'NTFS' or not flags.value & win32con.FILE_PERSISTENT_ACLS
            or win32file.GetDriveType(final_name(handle).anchor) == win32con.DRIVE_REMOTE):
        raise SandboxFileError('UNSUPPORTED_FILESYSTEM', '受限工作区需要支持持久 ACL 的本地 NTFS。')
    if transactional and not flags.value & win32con.FILE_SUPPORTS_TRANSACTIONS:
        raise SandboxFileError('UNSUPPORTED_FILESYSTEM', '该卷不支持条件发布所需的 NTFS 事务。')


def version(handle: pywintypes.HANDLE) -> str:
    '''以同一打开对象的身份、长度、修改时间和变更时间构造不透明条件。'''
    basic = _BasicInfo()
    if not _basic(int(handle), win32file.FileBasicInfo, ctypes.byref(basic), ctypes.sizeof(basic)):
        raise ctypes.WinError(ctypes.get_last_error())
    size = win32file.GetFileSize(handle)
    return f'{file_identity(handle)}:{size:x}:{basic.write:x}:{basic.change:x}'


@contextmanager
def pinned_directory(
    directory: Path, *, access: int = READ_ATTRIBUTES, root: Path | None = None,
    root_id: str | None = None, final_identity: AbstractContextManager[None] | None = None,
) -> Iterator[pywintypes.HANDLE]:
    '''逐级固定本地目录。示例：在 with pinned_directory(parent) 内完成打开和发布。'''
    # 每一级均禁止共享写与删除，拒绝重命名及重新配置重解析点的在途句柄。
    # 父目录锁不会禁止新增普通子项；目标名的竞争交给事务和仅新建原语。
    with ExitStack() as stack:
        for component in (*reversed(directory.parents), directory):
            # 宿主只做祖先句柄定位，业务需要的父目录访问权限由会话有效令牌核对。
            actor = final_identity if component == directory and final_identity else nullcontext()
            with actor:
                handle = named_handle(component, access if component == directory else READ_ATTRIBUTES)
            stack.callback(handle.Close)
            attr = attributes(handle)
            if not attr & win32con.FILE_ATTRIBUTE_DIRECTORY:
                raise SandboxFileError('TARGET_CHANGED', '路径组件已不再是普通目录。')
            if component == root and file_identity(handle) != root_id:
                raise SandboxFileError('TARGET_CHANGED', '工作区物理身份已变化。')
        yield handle


def native_error(error: OSError | pywintypes.error) -> SandboxFileError:
    '''把 Windows 错误映射到稳定的文件操作错误，不把权限拒绝当成目标不存在。'''
    code = getattr(error, 'winerror', None)
    if code in (5, 1314):
        return SandboxFileError('PERMISSION_DENIED', f'Windows 拒绝此访问（{code}）。')
    if code in (32, 33, 6800):
        return SandboxFileError('TARGET_CHANGED', f'文件正在使用或发生事务冲突（{code}）。')
    if code in (2, 3):
        return SandboxFileError('TARGET_NOT_FOUND', '找不到文件或父目录。')
    if code in (80, 183):
        return SandboxFileError('STALE_VERSION', '目标文件已存在，请完整重读。')
    return SandboxFileError('FILE_OPERATION_UNAVAILABLE', f'Windows 文件操作不可用（{code}）。')
