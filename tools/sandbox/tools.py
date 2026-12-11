'''定义本机沙箱工具的业务参数与模型说明，由宿主显式绑定会话后注册。'''

from collections.abc import Callable
from typing import Annotated, Literal, Protocol

from agent_org.harness import configuration as cfg

PathArgument = Annotated[str, {
    'minLength': 1,
    'description': '目标文件路径。相对路径从当前会话工作目录解析。',
}]
JobNumber = Annotated[int, {'minimum': 1, 'description': '本 Agent 已收到的正整数作业编号。'}]
InteractionNumber = Annotated[int | None, {
    'minimum': 1,
    'description': '可选。指定作业当前明确交互的短编号，过期答复会被拒绝。',
}]
Reply = dict[str, object]


class Invoke(Protocol):
    '''具体工具调用的宿主入口。示例：invoke('list_jobs', {}, auth=sid)。'''

    def __call__(self, name: str, arguments: dict[str, object], *, auth: str) -> Reply:
        '''转交业务字段和独立凭证，返回模型可见的结果。'''
        ...


def build_tools() -> tuple[Callable[..., Reply], ...]:
    '''把工具绑定到受信派发函数。示例：build_tools() 返回八个同步入口。'''

    def read_file(
        path: PathArgument,
        offset: Annotated[int, {'minimum': 0, 'description': 'UTF-8 字节偏移，默认从 0 开始。'}] = 0,
        max_bytes: Annotated[int | None, {
            'minimum': 1, 'maximum': cfg.FILE_READ_MAX_BYTES,
            'description': f'本页字节上限，省略时为 {cfg.FILE_READ_PAGE_BYTES} 字节。',
        }] = None,
        *,
        invoke: Invoke,
        auth: str,
    ) -> Reply:
        '''按页读取 UTF-8 文件。返回内容、完整标记及下一字节偏移。覆盖前须完整读取。'''
        return invoke('read_file', {'path': path, 'offset': offset, 'max_bytes': max_bytes}, auth=auth)

    def write_file(
        path: PathArgument,
        content: Annotated[str, {'description': '完整的新文件内容，使用 UTF-8 编码。'}],
        *,
        invoke: Invoke,
        auth: str,
    ) -> Reply:
        '''按已观测版本原子保存文件。未读取过的目标仅可新建。版本冲突后请完整重读。'''
        return invoke('write_file', {'path': path, 'content': content}, auth=auth)

    def powershell(
        command: Annotated[str, {'minLength': 1, 'description': '交给本机会话执行的原始 PowerShell 脚本。'}],
        yield_time_ms: Annotated[int, {
            'minimum': 0, 'maximum': cfg.JOB_MAX_YIELD_MS,
            'description': '本次前台等待的毫秒数，必填。到期后同一作业继续运行。',
        }],
        timeout_ms: Annotated[int, {
            'minimum': 1, 'maximum': cfg.JOB_MAX_TIMEOUT_MS,
            'description': '从实际启动计算的硬期限，单位毫秒，必填。到期请求终止进程组。',
        }],
        cwd: Annotated[str | None, {
            'minLength': 1, 'description': '工作目录，省略时用当前会话的目录。',
        }] = None,
        no_change_timeout_seconds: Annotated[float | None, {
            'exclusiveMinimum': 0, 'maximum': cfg.JOB_MAX_NO_CHANGE_SECONDS,
            'description': '可选。连续无新增进程输出时提前返回的秒数，省略时使用宿主策略。',
        }] = None,
        *,
        invoke: Invoke,
        auth: str,
    ) -> Reply:
        '''启动一次独立的 PowerShell 作业，返回短编号、状态、有界输出与返回原因。可通过编号续读或输入。'''
        return invoke('powershell', {
            'command': command,
            'cwd': cwd,
            'yield_time_ms': yield_time_ms,
            'timeout_ms': timeout_ms,
            'no_change_timeout_seconds': no_change_timeout_seconds,
        }, auth=auth)

    def read_job_output(
        job_id: JobNumber,
        cursor: Annotated[int | None, {
            'minimum': 0, 'description': '输出页起始游标，省略时从本 Agent 上次已收到的位置读取。',
        }] = None,
        *,
        invoke: Invoke,
        auth: str,
    ) -> Reply:
        '''读取原作业的增量输出、状态和交互。返回下一游标；缓存已淘汰的部分会标出缺失范围。'''
        return invoke('read_job_output', {'job_id': job_id, 'cursor': cursor}, auth=auth)

    def write_stdin(
        job_id: JobNumber,
        input: Annotated[str, {'description': '要写入原进程的原始文本，需要换行时在文本中带上换行。'}],
        interaction_id: InteractionNumber = None,
        *,
        invoke: Invoke,
        auth: str,
    ) -> Reply:
        '''向仍在运行的作业写入一次输入。可限定明确交互编号。提交结果待确认时请先核对作业状态。'''
        return invoke('write_stdin', {
            'job_id': job_id, 'input': input, 'interaction_id': interaction_id,
        }, auth=auth)

    def wait_job(
        job_ids: Annotated[list[JobNumber], {
            'minItems': 1, 'uniqueItems': True, 'description': '本 Agent 要等待的作业短编号列表。',
        }],
        wait_mode: Annotated[Literal['all', 'any'], {
            'description': 'all 等全部结束，any 等任一个结束。有待答交互、静默事件或异常可提前返回。',
        }],
        wait_timeout_ms: Annotated[int | None, {
            'minimum': 1, 'maximum': cfg.JOB_MAX_WAIT_MS,
            'description': f'单次等待期限（毫秒），默认 {cfg.JOB_DEFAULT_WAIT_MS}。到期后作业继续运行。',
        }] = None,
        *,
        invoke: Invoke,
        auth: str,
    ) -> Reply:
        '''有限等待已有作业并释放 Agent 执行名额。返回解除原因及各作业的当前结果。'''
        return invoke('wait_job', {
            'job_ids': job_ids, 'wait_mode': wait_mode, 'wait_timeout_ms': wait_timeout_ms,
        }, auth=auth)

    def cancel_job(job_id: JobNumber, *, invoke: Invoke, auth: str) -> Reply:
        '''请求终止本 Agent 的作业，返回已确认的状态。停止中或退出待确认时仍可查询。'''
        return invoke('cancel_job', {'job_id': job_id}, auth=auth)

    def list_jobs(*, invoke: Invoke, auth: str) -> Reply:
        '''列出当前绑定下本 Agent 可访问的作业，返回短编号、命令摘要、运行状态与交互状态。'''
        return invoke('list_jobs', {}, auth=auth)

    return (
        read_file, write_file, powershell, read_job_output,
        write_stdin, wait_job, cancel_job, list_jobs,
    )
