'''准备受限主令牌，按真实工作区持久登记授权与共享引用，并补偿未完成的变更。'''
from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING
from uuid import uuid4

from .files import FileLockRegistry, SandboxFileError
from .storage import connect

if TYPE_CHECKING or os.name == 'nt':
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security as security


@dataclass(frozen=True)
class SecurityContext:
    '''宿主私有的有效身份。示例：仅将 ctx.token 交给同会话的进程启动器。'''

    session_id: str
    workspace: Path
    profile: str
    token: pywintypes.HANDLE | None
    workspace_id: str


@contextmanager
def impersonate(context: SecurityContext) -> Iterator[None]:
    '''在当前文件操作的线程内使用所选令牌，离开后恢复原线程身份。'''
    if context.token is None:
        if context.profile != 'full-access':
            raise SandboxFileError('PERMISSION_DENIED', '受限会话缺少有效令牌。')
        yield
        return
    try:
        previous = security.OpenThreadToken(win32api.GetCurrentThread(),
                                            win32con.TOKEN_IMPERSONATE, True)
    except pywintypes.error as exc:
        if exc.winerror != 1008:  # ERROR_NO_TOKEN
            raise
        previous = None
    try:
        security.ImpersonateLoggedOnUser(context.token)
        try:
            yield
        finally:
            if previous is None:
                security.RevertToSelf()
            else:
                security.SetThreadToken(None, previous)
    finally:
        if previous is not None:
            previous.Close()


def _restricted(capability: str | None) -> tuple[pywintypes.HANDLE, str]:
    '''派生禁用高权限的写受限主令牌，返回令牌和实际登录 SID。'''
    rights = (win32con.TOKEN_QUERY | win32con.TOKEN_DUPLICATE
              | win32con.TOKEN_ASSIGN_PRIMARY | win32con.TOKEN_ADJUST_DEFAULT)
    with closing(security.OpenProcessToken(win32api.GetCurrentProcess(), rights)) as original:
        groups = security.GetTokenInformation(original, security.TokenGroups)
        login = next((sid for sid, flags in groups if flags & 0xc0000000 == 0xc0000000), None)
        if login is None:
            raise SandboxFileError('TOKEN_UNAVAILABLE', '原令牌缺少可核实的登录 SID。')
        restricting = [login, security.CreateWellKnownSid(security.WinWorldSid)]
        if capability is not None:
            restricting.append(security.ConvertStringSidToSid(capability))
        # DISABLE_MAX_PRIVILEGE | WRITE_RESTRICTED。附加 SID 检查只约束写操作。
        token = security.CreateRestrictedToken(original, 0x1 | 0x8, None, None,
                                               [(sid, 0) for sid in restricting])
    try:
        low = security.CreateWellKnownSid(security.WinLowLabelSid)
        security.SetTokenInformation(token, security.TokenIntegrityLevel,
                                     (low, security.SE_GROUP_INTEGRITY))
        dacl = security.GetTokenInformation(token, security.TokenDefaultDacl)
        if dacl is None:
            raise SandboxFileError('TOKEN_UNAVAILABLE', '无法核验受限令牌默认 DACL。')
        dacl.AddAccessAllowedAceEx(security.ACL_REVISION, 0, win32con.GENERIC_ALL, login)
        security.SetTokenInformation(token, security.TokenDefaultDacl, dacl)
        actual = {security.ConvertSidToStringSid(sid) for sid, _ in
                  security.GetTokenInformation(token, security.TokenRestrictedSids)}
        wanted = {security.ConvertSidToStringSid(sid) for sid in restricting}
        if (not security.IsTokenRestricted(token) or actual != wanted
                or security.GetTokenInformation(token, security.TokenIntegrityLevel)[0] != low
                or security.GetTokenInformation(token, security.TokenType) != security.TokenPrimary):
            raise SandboxFileError('TOKEN_UNAVAILABLE', '无法核实 Low 写受限主令牌。')
        return token, security.ConvertSidToStringSid(login)
    except BaseException:
        token.Close()
        raise


def _capability() -> str:
    '''为一个实际工作区生成独立的非账户限制 SID。'''
    value = uuid4().bytes
    parts = [str(int.from_bytes(value[start:start + 4], 'little')) for start in range(0, 16, 4)]
    return 'S-1-5-21-' + '-'.join(parts)


class WorkspaceSecurity:
    '''共享授权登记。示例：ctx = security.acquire(sid, root, "workspace-write")。'''

    def __init__(self, state_directory: Path) -> None:
        '''在宿主私有库中登记授权意图，按会话保留不可继承的主令牌。'''
        self._state: Path = state_directory.absolute()
        self._guard: RLock = RLock()
        self._roots: FileLockRegistry = FileLockRegistry()
        self._contexts: dict[str, SecurityContext] = {}
        with closing(connect(self._state)) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS workspace_grants(
                    root TEXT PRIMARY KEY, path TEXT NOT NULL, sid TEXT NOT NULL, phase TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workspace_refs(
                    session TEXT PRIMARY KEY, root TEXT NOT NULL, profile TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workspace_acl(
                    root TEXT, object TEXT, path TEXT NOT NULL, original TEXT NOT NULL,
                    desired TEXT NOT NULL, PRIMARY KEY(root,object));
            ''')

    @staticmethod
    def probe_restricted() -> None:
        '''仅探测令牌构建，目录相关条件在绑定时核验。示例：security.probe_restricted()。'''
        if os.name != 'nt':
            raise SandboxFileError('BACKEND_UNAVAILABLE', '需要 Windows 本机安全 API。')
        try:
            token, _ = _restricted(None)
            token.Close()
        except pywintypes.error as exc:
            raise SandboxFileError('TOKEN_UNAVAILABLE', f'无法创建受限令牌（{exc.winerror}）。') from exc

    def acquire(self, session_id: str, workspace: Path, profile: str) -> SecurityContext:
        '''按物理目录核对权限，持久化增量并读回确认后才交付令牌与绑定引用。'''
        if os.name != 'nt':
            raise SandboxFileError('BACKEND_UNAVAILABLE', '本机后端需要 Windows。')
        from .win_handles import file_identity, final_name, local_path, pinned_directory, require_local_ntfs
        if profile not in ('read-only', 'workspace-write', 'full-access'):
            raise SandboxFileError('UNSUPPORTED_PROFILE', '未知 Windows 权限模式。')
        path = local_path(Path.cwd(), workspace)
        if path == path.parent or self._state.is_relative_to(path) or path.is_relative_to(self._state):
            raise SandboxFileError('UNSAFE_WORKSPACE', '工作区必须独立于卷根和宿主状态目录。')
        try:
            with pinned_directory(path) as handle:
                if profile != 'full-access':
                    require_local_ntfs(handle)
                root = file_identity(handle)
                real = final_name(handle)
        except (OSError, pywintypes.error) as exc:
            from .win_handles import native_error
            raise native_error(exc) from exc
        if real != path:
            raise SandboxFileError('UNSAFE_WORKSPACE', '请使用受管目录的实际完整路径。')
        token: pywintypes.HANDLE | None = None
        prepared = False
        with self._roots.hold(root), closing(connect(self._state)) as db:
            try:
                ref = db.execute('SELECT root,profile FROM workspace_refs WHERE session=?',
                                 (session_id,)).fetchone()
                if ref and tuple(ref) != (root, profile):
                    raise SandboxFileError('BINDING_CONFLICT', '该会话已经绑定到其他资源。')
                if existing := self._contexts.get(session_id):
                    self.check(existing)
                    return existing
                row = db.execute('SELECT sid,phase FROM workspace_grants WHERE root=?',
                                 (root,)).fetchone()
                if row and row['phase'] != 'active':
                    raise SandboxFileError('CLEANUP_PENDING', '工作区授权仍待核实或清理。')
                sid = row['sid'] if row else _capability()
                if profile != 'full-access':
                    token, login = _restricted(sid if profile == 'workspace-write' else None)
                    if profile == 'workspace-write' and not row:
                        self._prepare(db, path, root, sid, login)
                        prepared = True
                    else:
                        self._verify(db, path, root, sid, login, bool(row))
                with db:
                    if profile == 'workspace-write':
                        db.execute("UPDATE workspace_grants SET phase='active' WHERE root=?", (root,))
                    if ref is None:
                        db.execute('INSERT INTO workspace_refs VALUES(?,?,?)',
                                   (session_id, root, profile))
                prepared = False
                context = SecurityContext(session_id, path, profile, token, root)
                with self._guard:
                    self._contexts[session_id] = context
                return context
            except BaseException as exc:
                if token is not None:
                    token.Close()
                if prepared:
                    self._restore(db, root)
                if isinstance(exc, (OSError, pywintypes.error)):
                    from .win_handles import native_error
                    raise native_error(exc) from exc
                raise

    def _prepare(
        self, db: sqlite3.Connection, path: Path, root: str, sid: str, login: str,
    ) -> None:
        '''先完整扫描并记录现状，再逐对象应用。中断时只补偿当前意图的实际增量。'''
        from .win_grants import descriptor, desired, set_descriptor, verify_read_only, walk_objects
        from .win_handles import file_identity
        plan: list[tuple[str, str, str, str, str]] = []
        for item, handle, directory in walk_objects(path, writable=False):
            if item == path and file_identity(handle) != root:
                raise SandboxFileError('TARGET_CHANGED', '登记前工作区目录已被替换。')
            original = descriptor(handle)
            after = desired(original, sid, directory, item == path)
            # 先核实即将生效的 Low 策略。已有只读会话可能仍在运行，不能先降低
            # 完整性标签，等到事后才发现目录向登录 SID 或 Everyone 授予写权限。
            verify_read_only(after, login)
            plan.append((root, file_identity(handle), str(item), original, after))
        with db:
            # 只在数据库事务中检查授权范围并批量登记；目录扫描和 ACL I/O 在事务外。
            db.execute('BEGIN IMMEDIATE')
            for previous, in db.execute('SELECT path FROM workspace_grants'):
                other = Path(previous)
                if path.is_relative_to(other) or other.is_relative_to(path):
                    raise SandboxFileError('WORKSPACE_OVERLAP', '已有写入授权的工作区与该目录重叠。')
            db.execute("INSERT INTO workspace_grants VALUES(?,?,?,'preparing')",
                       (root, str(path), sid))
            db.executemany('INSERT INTO workspace_acl VALUES(?,?,?,?,?)', plan)
        try:
            for item, handle, _ in walk_objects(path, writable=True):
                if item == path and file_identity(handle) != root:
                    raise SandboxFileError('TARGET_CHANGED', '应用授权前工作区目录已被替换。')
                row = db.execute('SELECT original,desired FROM workspace_acl WHERE root=? AND object=?',
                                 (root, file_identity(handle))).fetchone()
                if row is None or descriptor(handle) != row['original']:
                    raise SandboxFileError('TARGET_CHANGED', '登记期间工作区对象或权限已变化。')
                if row['original'] != row['desired']:
                    set_descriptor(handle, row['desired'])
                if descriptor(handle) != row['desired']:
                    raise SandboxFileError('SECURITY_DESCRIPTOR_UNSUPPORTED', '授权读回不一致。')
            self._verify(db, path, root, sid, login, True)
        except BaseException:
            self._restore(db, root)
            raise

    @staticmethod
    def _verify(
        db: sqlite3.Connection, path: Path, root: str, sid: str, login: str, granted: bool,
    ) -> None:
        '''共享授权前核实继承与受限 SID 的写入范围；严格子文件可继续维持原有保护。'''
        from .win_grants import descriptor, desired, verify_read_only, walk_objects
        from .win_handles import file_identity
        try:
            for item, handle, directory in walk_objects(path, writable=False):
                if item == path and file_identity(handle) != root:
                    raise SandboxFileError('TARGET_CHANGED', '验证时工作区目录已被替换。')
                current = descriptor(handle)
                verify_read_only(current, login)
                if granted:
                    row = db.execute('SELECT desired FROM workspace_acl WHERE root=? AND object=?',
                                     (root, file_identity(handle))).fetchone()
                    if row:
                        expected = row['desired']
                    else:
                        expected = desired(current, sid, directory, item == path)
                    if current != expected:
                        raise SandboxFileError('SECURITY_DESCRIPTOR_UNSUPPORTED', '工作区授权已发生变化。')
        except BaseException:
            if granted:
                with db:
                    db.execute("UPDATE workspace_grants SET phase='quarantined' WHERE root=?", (root,))
            raise

    def check(self, context: SecurityContext) -> None:
        '''每次副作用准入前检查引用与隔离状态，已经释放的旧绑定不能继续使用。'''
        with self._guard, closing(connect(self._state)) as db:
            row = db.execute('''SELECT r.root, r.profile, g.phase FROM workspace_refs r
                LEFT JOIN workspace_grants g ON r.root=g.root WHERE r.session=?''',
                             (context.session_id,)).fetchone()
            if (self._contexts.get(context.session_id) is not context or row is None
                    or row['root'] != context.workspace_id or row['profile'] != context.profile):
                raise SandboxFileError('SESSION_CLOSED', '授权引用已经关闭。')
            if row['phase'] not in (None, 'active'):
                raise SandboxFileError('CLEANUP_PENDING', '工作区的安全边界待核实。')
            if context.profile == 'workspace-write' and row['phase'] != 'active':
                raise SandboxFileError('CLEANUP_PENDING', '可写会话缺少已核实的工作区授权。')

    def release(self, session_id: str) -> None:
        '''释放一个已停止派发的会话；最后一个引用关闭时撤销授权。可安全重复调用。'''
        with closing(connect(self._state)) as db:
            row = db.execute('SELECT root FROM workspace_refs WHERE session=?',
                             (session_id,)).fetchone()
            if row is None:
                self.detach(session_id)
                return
            root = row['root']
            with self._roots.hold(root):
                self.detach(session_id)
                others = db.execute('SELECT 1 FROM workspace_refs WHERE root=? AND session<>? LIMIT 1',
                                    (root, session_id)).fetchone()
                if not others:
                    self._restore(db, root)
                with db:
                    db.execute('DELETE FROM workspace_refs WHERE session=?', (session_id,))

    def detach(self, session_id: str) -> None:
        '''宿主停机且进程组已回收时仅释放内存令牌。例如恢复时按同一 ID 重新 acquire。'''
        with self._guard:
            context = self._contexts.pop(session_id, None)
            if context is not None and context.token is not None:
                context.token.Close()

    @staticmethod
    def _restore(db: sqlite3.Connection, root: str) -> None:
        '''仅对匹配意图或基线的句柄补偿，第三方改动使该工作区保持待清理。'''
        from .win_grants import descriptor, restored_new, set_descriptor, walk_objects
        from .win_handles import file_identity, open_identity, pinned_directory
        row = db.execute('SELECT path,sid FROM workspace_grants WHERE root=?', (root,)).fetchone()
        if row is None:
            return
        path = Path(row['path'])
        with db:
            db.execute("UPDATE workspace_grants SET phase='cleaning' WHERE root=?", (root,))
        original_by_path: dict[Path, str] = {}
        remaining = {r[0] for r in db.execute('SELECT object FROM workspace_acl WHERE root=?',
                                              (root,))}
        try:
            for item, handle, directory in walk_objects(path, writable=True):
                identity = file_identity(handle)
                remaining.discard(identity)
                if item == path and identity != root:
                    raise SandboxFileError('TARGET_CHANGED', '工作区目录已被替换。')
                plan = db.execute(
                    'SELECT original,desired FROM workspace_acl WHERE root=? AND object=?',
                    (root, identity),
                ).fetchone()
                current = descriptor(handle)
                if plan:
                    old = plan['original']
                    if current not in (old, plan['desired']):
                        raise SandboxFileError('CLEANUP_PENDING', '对象安全属性已由其他主体修改。')
                else:
                    old = restored_new(current, original_by_path[item.parent],
                                       row['sid'], directory)
                if current != old:
                    set_descriptor(handle, old)
                    if descriptor(handle) != old:
                        raise SandboxFileError('CLEANUP_PENDING', '无法核实原访问控制已经恢复。')
                if directory:
                    original_by_path[item] = old
            # 已删除的原对象无需撤权；若原对象移到了别处，保留待清理登记，
            # 绝不能跟随它到工作区外修改安全描述符。
            if remaining:
                with pinned_directory(path, root=path, root_id=root) as volume:
                    # 同参数先按已知根身份打开成功。NTFS 对已失效的 64 位文件引用
                    # 会返回 87；其它导致参数无效的卷或访问方式不能据此当作已删除。
                    with closing(open_identity(volume, root)) as same_root:
                        if file_identity(same_root) != root:
                            raise SandboxFileError('CLEANUP_PENDING', '无法核实卷内文件编号。')
                    for identity in remaining:
                        try:
                            handle = open_identity(volume, identity)
                        except pywintypes.error as exc:
                            if exc.winerror in (2, 3, 87):
                                continue
                            raise
                        handle.Close()
                        raise SandboxFileError('CLEANUP_PENDING', '已授权的对象已离开工作区。')
        except (OSError, pywintypes.error) as exc:
            raise SandboxFileError('CLEANUP_PENDING', 'Windows 尚未确认工作区授权回收。') from exc
        with db:
            db.execute('DELETE FROM workspace_acl WHERE root=?', (root,))
            db.execute('DELETE FROM workspace_grants WHERE root=?', (root,))

    def recover(self, *, exclude: set[str] | None = None) -> None:
        '''宿主重启时核实准备或清理中的工作区，保留已发布会话的授权引用。'''
        with closing(connect(self._state)) as db:
            rows = db.execute("SELECT root,phase FROM workspace_grants WHERE phase<>'active'").fetchall()
            for root, phase in rows:
                if phase == 'quarantined' or (exclude and root in exclude):
                    continue
                try:
                    with self._roots.hold(root):
                        current = db.execute('SELECT phase FROM workspace_grants WHERE root=?',
                                             (root,)).fetchone()
                        if current and current['phase'] in ('preparing', 'cleaning'):
                            self._restore(db, root)
                except SandboxFileError:
                    # 未核实的工作区保持 cleaning，独立工作区仍可使用。
                    continue
