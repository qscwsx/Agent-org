'''用 Windows 属性列表把 PowerShell 原子地加入专属 Job Object，并管理原生管道。'''

from __future__ import annotations

import ctypes
from ctypes import wintypes as w
from contextlib import ExitStack, contextmanager
import msvcrt
import os
from pathlib import Path
from threading import RLock
from typing import BinaryIO, Iterator
from uuid import uuid4

import pywintypes
import win32api
import win32con
import win32event
import win32job
import win32process

from agent_org.harness import configuration as cfg


class _StartupInfo(ctypes.Structure):
    '''描述 STARTUPINFOW 的标准流及窗口参数，供扩展启动结构嵌入。'''

    _fields_ = [
        ('cb', w.DWORD), ('lpReserved', w.LPWSTR), ('lpDesktop', w.LPWSTR),
        ('lpTitle', w.LPWSTR), ('dwX', w.DWORD), ('dwY', w.DWORD),
        ('dwXSize', w.DWORD), ('dwYSize', w.DWORD), ('dwXCountChars', w.DWORD),
        ('dwYCountChars', w.DWORD), ('dwFillAttribute', w.DWORD), ('dwFlags', w.DWORD),
        ('wShowWindow', w.WORD), ('cbReserved2', w.WORD), ('lpReserved2', w.LPVOID),
        ('hStdInput', w.HANDLE), ('hStdOutput', w.HANDLE), ('hStdError', w.HANDLE),
    ]


class _ExtendedStartup(ctypes.Structure):
    '''在启动结构尾部传入句柄白名单和 Job 列表。'''

    _fields_ = [('startup', _StartupInfo), ('attributes', w.LPVOID)]


class _ProcessInfo(ctypes.Structure):
    '''接收 Windows 返回的主进程和挂起线程句柄。'''

    _fields_ = [
        ('process', w.HANDLE), ('thread', w.HANDLE),
        ('pid', w.DWORD), ('tid', w.DWORD),
    ]


class _PortAssociation(ctypes.Structure):
    '''将空 Job Object 的状态变化投递到本作业独占的完成端口。'''

    _fields_ = [('key', w.LPVOID), ('port', w.HANDLE)]


_kernel = ctypes.WinDLL('kernel32', use_last_error=True)
_advapi = ctypes.WinDLL('advapi32', use_last_error=True)
_size = ctypes.c_size_t
_kernel.InitializeProcThreadAttributeList.argtypes = [
    w.LPVOID, w.DWORD, w.DWORD, ctypes.POINTER(_size),
]
_kernel.UpdateProcThreadAttribute.argtypes = [
    w.LPVOID, w.DWORD, _size, w.LPVOID, _size, w.LPVOID, w.LPVOID,
]
_kernel.DeleteProcThreadAttributeList.argtypes = [w.LPVOID]
_kernel.DeleteProcThreadAttributeList.restype = None
_process_args = [
    w.LPCWSTR, w.LPWSTR, w.LPVOID, w.LPVOID, w.BOOL, w.DWORD,
    w.LPVOID, w.LPCWSTR, ctypes.POINTER(_ExtendedStartup), ctypes.POINTER(_ProcessInfo),
]
_kernel.CreateProcessW.argtypes = _process_args
_advapi.CreateProcessAsUserW.argtypes = [w.HANDLE, *_process_args]
_kernel.CreateIoCompletionPort.argtypes = [w.HANDLE, w.HANDLE, _size, w.DWORD]
_kernel.CreateIoCompletionPort.restype = w.HANDLE
_kernel.GetQueuedCompletionStatus.argtypes = [
    w.HANDLE, ctypes.POINTER(w.DWORD), ctypes.POINTER(_size),
    ctypes.POINTER(w.LPVOID), w.DWORD,
]
_kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
_kernel.OpenThread.argtypes = [w.DWORD, w.BOOL, w.DWORD]
_kernel.OpenThread.restype = w.HANDLE
_kernel.CancelSynchronousIo.argtypes = [w.HANDLE]


def _check(result: int) -> None:
    '''在失败的 Win32 调用处立即取得错误码，例如 _check(CreateProcessW(...))。'''
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _attributes(handles: list[int], job: int) -> Iterator[ctypes.Array]:
    '''为一次创建保活属性内存，示例 with _attributes(child_handles, job) as attrs。'''
    count = 2
    length = _size()
    _kernel.InitializeProcThreadAttributeList(None, count, 0, ctypes.byref(length))
    buffer = ctypes.create_string_buffer(length.value)
    _check(_kernel.InitializeProcThreadAttributeList(buffer, count, 0, ctypes.byref(length)))
    inherited = (w.HANDLE * len(handles))(*handles)
    jobs = (w.HANDLE * 1)(job)
    try:
        # 两个属性值必须一直保活到 CreateProcess 返回。
        for attribute, array in ((0x20002, inherited), (0x2000D, jobs)):
            _check(_kernel.UpdateProcThreadAttribute(
                buffer, 0, attribute, array, ctypes.sizeof(array), None, None,
            ))
        yield buffer
    finally:
        _kernel.DeleteProcThreadAttributeList(buffer)


def _job_name(job_id: str) -> str:
    '''生成重启可重查的内核对象名，示例 _job_name(uuid4().hex)。'''
    if not job_id or not all(char.isascii() and (char.isalnum() or char == '-') for char in job_id):
        raise ValueError('INVALID_JOB_ID')
    return 'Global\\AgentOrg.Job.' + job_id


def _active(job: pywintypes.HANDLE) -> int:
    '''查询 Windows 确认的在组进程数，例如 _active(job) == 0。'''
    accounting = win32job.QueryInformationJobObject(
        job, win32job.JobObjectBasicAccountingInformation,
    )
    return accounting['ActiveProcesses']


def recover_job(job_id: str) -> bool:
    '''重启时查证旧组并终止残留成员。例如 recover_job(job_id) 为真才可重绑。'''
    try:
        job = win32job.OpenJobObject(
            win32job.JOB_OBJECT_QUERY | win32job.JOB_OBJECT_TERMINATE | win32con.SYNCHRONIZE,
            False, _job_name(job_id),
        )
    except pywintypes.error as error:
        # 创建进程的同时完成入组。对象不存在时没有未入组的挂起子进程。
        return error.winerror == 2  # ERROR_FILE_NOT_FOUND
    try:
        if _active(job):
            win32job.TerminateJobObject(job, 1)
            win32event.WaitForSingleObject(job, int(cfg.JOB_CLEANUP_TIMEOUT_SECONDS * 1000))
        return _active(job) == 0
    except pywintypes.error:
        return False
    finally:
        job.Close()


def _script(command: str, host: Path | None, control: list[int]) -> str:
    '''建立 PowerShell 自己解析的 Unicode 脚本，示例 _script("echo '会议'", None, [])。'''
    # 长度和引号皆由 Unicode 环境块传递，不把业务输入嵌入 cmd.exe 命令行。
    # Low 令牌可能处于 ConstrainedLanguage，不能依赖受限的 .NET 属性赋值。
    prelude = (
        'if ([Console]::InputEncoding.CodePage -ne 65001 -or '
        '[Console]::OutputEncoding.CodePage -ne 65001) {\n'
        '    throw "Invalid private console encoding"\n}\n'
        '$OutputEncoding=[Console]::OutputEncoding\n'
    )
    script = "'" + command.replace("'", "''") + "'"
    if host is None:
        # 由所选 PowerShell 单独解析原脚本，使 using 等顶层声明保持其语法位置。
        body = prelude + 'Invoke-Expression -Command ' + script + '\nif (!$?) { exit 1 }'
    else:
        # 路径及脚本均作为字面字符串传递。加载失败使该次进程失败，不能切换后端。
        assembly = "'" + str(host).replace("'", "''") + "'"
        events, answers = control
        body = (
            prelude + f'$module=Import-Module -Name {assembly} -PassThru -ErrorAction Stop\n'
            "$entry=$module.ExportedCmdlets['Invoke-AgentOrgCommandHost']\n"
            'if (!$entry) { throw "Missing PowerShell Host cmdlet" }\n'
            f'$rc=& $entry -Script {script} -EventHandle {events} '
            f'-AnswerHandle {answers} -FrameBudget {cfg.JOB_INTERACTION_MAX_BYTES}\nexit $rc'
        )
    return body


def _launcher(
    shell: Path, script: str,
) -> tuple[Path, ctypes.Array, ctypes.Array]:
    '''准备固定的控制台初始化及 Unicode 环境块。示例 app, argv, env = _launcher(pwsh, body)。

    .NET 启动时缓存控制台代码页，需在 PowerShell 启动前初始化本作业自己的隐藏控制台。
    系统 cmd 只执行固定 chcp 和绑定的绝对程序，继承相同令牌及不可脱离的 Job Object。
    '''
    system = Path(win32api.GetSystemDirectory())
    app = system / 'cmd.exe'
    key = 'AGENTORG_COMMAND_' + uuid4().hex.upper()
    exe, src = key + '_EXE', key + '_SRC'
    env = cfg.sandbox_process_environment()
    env[exe] = str(shell)
    env[src] = f'Remove-Item Env:{src},Env:{exe} -ErrorAction Stop\n' + script
    # Windows 环境块按不区分大小写的名称排序并以双 NUL 结束。
    values = [name + '=' + env[name] for name in sorted(env, key=str.casefold)]
    block = ctypes.create_unicode_buffer('\0'.join(values) + '\0')
    # PowerShell 先消费并擦除传输变量，再运行脚本；cmd 不展开脚本内容。
    bootstrap = f'Invoke-Expression -Command $env:{src}'
    line = (
        f'"{app}" /d /q /v:off /s /c ""{system / "chcp.com"}" 65001 >nul && '
        f'"%{exe}%" -NoLogo -NoProfile -OutputFormat Text -Command "{bootstrap}""'
    )
    return app, ctypes.create_unicode_buffer(line), block


class WindowsProcess:
    '''持有一次原生进程组及三个管道。

    示例：group = WindowsProcess(job_id)，prepare 后先启动两路读取，再 resume。
    wait_group 返回时 Windows 已确认主进程和全部受管子进程均已退出。
    '''

    def __init__(self, job_id: str, host_assembly: Path | None = None) -> None:
        '''预留 Python 资源所有者，示例 WindowsProcess(uuid4().hex)。'''
        self.name: str = _job_name(job_id)
        self._host: Path | None = host_assembly
        self.job: pywintypes.HANDLE | None = None
        self.port: pywintypes.HANDLE | None = None
        self.process: pywintypes.HANDLE | None = None
        self.thread: pywintypes.HANDLE | None = None
        self.streams: dict[str, BinaryIO] = {}
        self._lock: RLock = RLock()

    def prepare(self, shell: Path, token: object | None, cwd: Path, command: str) -> None:
        '''建组并挂起创建进程。示例 group.prepare(pwsh, context.token, root, "pwd")。

        只有显式传入 None 才选宿主令牌。原生创建以同一调用带入指定令牌与 Job。
        创建后尚未运行用户脚本，调用者负责在任何后续异常中回收该组。
        '''
        job = win32job.CreateJobObject(None, self.name)
        if win32api.GetLastError() == 183:  # ERROR_ALREADY_EXISTS，不能复用其他组。
            job.Close()
            raise FileExistsError('JOB_OBJECT_EXISTS')
        self.job = job
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        port = _kernel.CreateIoCompletionPort(w.HANDLE(-1), None, 0, 1)
        _check(port)
        self.port = pywintypes.HANDLE(port)
        assoc = _PortAssociation(1, port)
        _check(_kernel.SetInformationJobObject(
            int(job), win32job.JobObjectAssociateCompletionPortInformation,
            ctypes.byref(assoc), ctypes.sizeof(assoc),
        ))
        with ExitStack() as child_ends:
            handles: list[int] = []
            streams = ['stdin', 'stdout', 'stderr']
            if self._host is not None:
                streams.extend(('events', 'answers'))
            for stream in streams:
                read, write = os.pipe()
                input_pipe = stream in {'stdin', 'answers'}
                child, parent = (read, write) if input_pipe else (write, read)
                child_ends.callback(os.close, child)
                self.streams[stream] = os.fdopen(parent, 'wb' if input_pipe else 'rb', 0)
                value = msvcrt.get_osfhandle(child)
                os.set_handle_inheritable(value, True)
                handles.append(value)
            with _attributes(handles, int(job)) as attrs:
                si = _ExtendedStartup()
                si.startup.cb = ctypes.sizeof(si)
                si.startup.dwFlags = win32con.STARTF_USESTDHANDLES | win32con.STARTF_USESHOWWINDOW
                si.startup.wShowWindow = win32con.SW_HIDE
                si.startup.hStdInput, si.startup.hStdOutput, si.startup.hStdError = handles[:3]
                si.attributes = ctypes.cast(attrs, w.LPVOID)
                pi = _ProcessInfo()
                app, argv, env = _launcher(shell, _script(command, self._host, handles[3:]))
                # 每个作业独占隐藏控制台，使 chcp 不改变宿主或其他 Agent 的输出。
                flags = (
                    0x80000 | win32con.CREATE_SUSPENDED | win32con.CREATE_NEW_CONSOLE
                    | win32con.CREATE_UNICODE_ENVIRONMENT
                )
                args = (
                    str(app), argv, None, None, True, flags, env,
                    str(cwd), ctypes.byref(si), ctypes.byref(pi),
                )
                if token is None:
                    _check(_kernel.CreateProcessW(*args))
                else:
                    _check(_advapi.CreateProcessAsUserW(int(token), *args))
                self.process = pywintypes.HANDLE(pi.process)
                self.thread = pywintypes.HANDLE(pi.thread)

    def resume(self) -> None:
        '''放行挂起的首线程，示例 group.resume()。'''
        if win32process.ResumeThread(self.thread) != 1:
            raise OSError('UNEXPECTED_THREAD_SUSPEND_COUNT')
        self.thread.Close()
        self.thread = None

    def terminate(self) -> None:
        '''向整组发出终止请求，示例 group.terminate() 后另行核实退出。'''
        with self._lock:
            if self.job is not None:
                win32job.TerminateJobObject(self.job, 1)

    def empty(self) -> bool:
        '''启动失败时核实该组有无成员，示例 group.empty()。'''
        with self._lock:
            return self.job is None or _active(self.job) == 0

    def wait_group(self) -> int:
        '''等待主进程与组内其余进程，示例 code = group.wait_group()。

        主进程退出后查组计数。尚有子进程则等完成端口通知，端口丢包时有限期复核。
        '''
        win32event.WaitForSingleObject(self.process, win32event.INFINITE)
        exit_code = win32process.GetExitCodeProcess(self.process)
        message, key, value = w.DWORD(), _size(), w.LPVOID()
        while not self.empty():
            ok = _kernel.GetQueuedCompletionStatus(
                int(self.port), ctypes.byref(message), ctypes.byref(key), ctypes.byref(value),
                int(cfg.JOB_CLEANUP_TIMEOUT_SECONDS * 1000),
            )
            if not ok and ctypes.get_last_error() != 258:  # WAIT_TIMEOUT 仅触发复核。
                raise ctypes.WinError(ctypes.get_last_error())
        return exit_code

    def confirm_termination(self) -> bool:
        '''有限等待异常启动后的清理，示例 group.confirm_termination()。'''
        if self.empty():
            return True
        self.terminate()
        if self.process:
            win32event.WaitForSingleObject(
                self.process, int(cfg.JOB_CLEANUP_TIMEOUT_SECONDS * 1000),
            )
        return self.empty()

    def interrupt_pipe(self, thread_id: int) -> None:
        '''取消本宿主线程尚未结束的管道 I/O，示例整组退出后收回尾读线程。'''
        # CancelSynchronousIo 要求 THREAD_TERMINATE 访问位；这里只取消 I/O。
        handle = _kernel.OpenThread(0x0001, False, thread_id)
        if not handle:
            return
        thread = pywintypes.HANDLE(handle)
        try:
            _kernel.CancelSynchronousIo(int(thread))
        finally:
            thread.Close()

    def close(self) -> None:
        '''释放本作业所持流和内核句柄，示例 group.close()。'''
        with self._lock:
            for stream in self.streams.values():
                stream.close()
            for handle in (self.thread, self.process, self.port, self.job):
                if handle is not None:
                    handle.Close()
            self.thread = self.process = self.port = self.job = None
