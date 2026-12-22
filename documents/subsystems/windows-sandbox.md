# Windows 沙箱

[应用宿主](../../src/agent_org/host/application.py)默认创建一个 `SandboxManager`，管理 Windows 本机后端的绑定、工作区授权和命令作业。每个 `SandboxSession` 对应一个项目、事项和 Agent 的一代绑定。Worker 持有这代绑定的工具入口，作业通知与回执由 [Harness 后台作业调度](background-jobs.md)处理。

[建立绑定](#建立绑定) · [权限与审批](#权限与审批) · [沙箱工具](#沙箱工具与权限操作) · [文件读写](#文件读写) · [命令与作业](#命令与作业) · [暂停、重绑与恢复](#暂停重绑与恢复) · [参数与验证入口](#参数与验证入口)

## 建立绑定

在 Windows 安装[项目 Python 依赖](../../src/agent_org/harness/requirements.txt)（含 `pywin32`），将项目的 `src` 加入 `PYTHONPATH`。建立绑定前准备好两个互不包含的目录。

- **宿主状态目录**由管理器按需创建，默认是用户主目录下的 `.agent-org/sandbox`。一个管理器独占 `sandbox.owner`，第二个管理器打开同一目录会收到 `STATE_DIRECTORY_BUSY`。同一管理器内的绑定共享文件锁、授权登记和作业名额。传入 `Host(sandbox_directory=None)` 可跳过内置管理器的创建。
- **工作区**须事先存在。使用真实的本地盘符绝对路径，不能是卷根，也不能含 `..`。宿主账户需要有足够权限核对目录及管理授权。只读和工作区可写模式都要求支持持久 ACL 的本地 NTFS。凡有效的 `fs.write` 为 `allow` 或 `ask`，绑定时还要通过工作区的 NTFS 事务探测，包括完全访问模式。探测使用实际会话令牌打开工作区的事务句柄，不能仅凭宿主账户可写判断绑定能否成功。

以下接入片段为一次新派工显式指定请求标识，假定工作区已建好且已安装 PowerShell 7。后文的重绑示例沿用这里的宿主与 Worker。将示例路径替换为独立目录，确保在调用方的 `finally` 中执行 `host.close()`。使用结束时按[暂停、重绑与恢复](#暂停重绑与恢复)选择关闭方式。

```python
from pathlib import Path

from agent_org.host import Host
from agent_org.sandbox import PermissionProfile, SessionBinding

host = Host(sandbox_directory=Path("D:/AgentOrg/host-state"))
manager = host.sandbox
assert manager is not None
backends = manager.list_backends()
profiles = manager.list_profiles("windows-native")
binding = SessionBinding(
    project_id="采购",
    task_id="报价复核",
    agent_id="quote-1",
    workspace=Path("D:/AgentOrg/work/quotes"),
    profile_id=PermissionProfile.WORKSPACE_WRITE,
    operations={"fs.read": "allow", "fs.write": "allow", "command.run": "allow"},
)
session = manager.open_session(binding, request_id="报价复核的派工编号")
description = manager.describe_session(session.session_id)
state = host.open_worker(binding.agent_id)
state.attach_sandbox(manager, auth=session.session_id)
snapshot = host.tools.snapshot(state=state)
```

首次派工也可直接调用 `state = host.open_worker(binding.agent_id, binding=binding)`，由宿主创建并挂载绑定，管理器自动生成请求标识。两种方式任选一种。同一宿主内，Worker ID 在释放前不能重复登记，且须与 `binding.agent_id` 一致。手动挂载时，已接管过绑定的 Worker 还会核对项目与事项。需要对账时，用上例的分步方式，保存 `session.session_id`，同一派工重试复用 `request_id`。同一状态库内若用原请求标识变更绑定参数或前驱会话，将收到 `REQUEST_CONFLICT`。

`list_backends()` 返回后端可用状态和原因。`list_profiles("windows-native")` 只做初步探测，受限令牌可用时两种受限模式仍标记为 `verify_at_binding`。管理器在建立绑定时核实实际目录与权限，按需探测文件事务和命令执行器。`describe_session()` 返回代次、状态、原因及有效操作策略。判断是否能执行还须看 `state`，暂停中的绑定也能显示原策略。[管理入口](../../src/agent_org/sandbox/manager.py) · [绑定与权限契约](../../src/agent_org/sandbox/contracts.py)

### 绑定与调用标识

[WorkerRuntime.attach_sandbox](../../src/agent_org/harness/runtime.py) 核对挂载归属，并按工具定义 ID 注册批次钩子。独立调用方可直接[接入指定会话](tool-adapter.md#直接接入沙箱)。两种入口共用 [SandboxTools](../../src/agent_org/harness/sandbox_tools.py) 的批次准备、作业编号和回执处理。工具目录取决于注册、开关、作用域和本步选择。查询目录不访问沙箱。模型回合单独取得环境说明，实际操作仍由沙箱按本次凭证核验。卸载时先撤下钩子，最后一个使用者退出后释放订阅和回调。

| 标识 | 核验方式 |
| --- | --- |
| `worker_id` | 挂载时与工作区绑定的 `agent_id` 匹配，恢复时还要核对[历史归属](worker.md#运行时工具作用域与历史)。 |
| `call.id` | 在原绑定内配对结果、查找回执。独立会话之间可使用相同的调用号。 |
| `session_id` | 沙箱为每代绑定生成，在同一状态库内以主键约束唯一。可信上层以内部字段 `auth` 逐次传入。模型不能提交凭证或用调用号代替凭证。 |

例如 [`read_file`](../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py) 只向模型公开业务参数和适用的扩展字段。[工具包装器](../../src/agent_org/harness/capabilities/tools/builtin/sandbox.py)在当前调用上下文绑定入口和逐项传入的 `auth`，退出时解除绑定。工具函数调用 [`sandbox.read_file`](../../src/agent_org/sandbox/operations.py)，接入层携带原调用号、用途和写入条件请求 [`SandboxSession.execute()`](../../src/agent_org/sandbox/session.py)。[`require_session()`](../../src/agent_org/sandbox/manager.py) 核实凭证指向预期会话对象，后端再检查状态、资源边界和具体操作权限。工具名可不同于沙箱动作名。可信宿主的 `session.invoke()` 会自行使用本代身份，工具包装器不使用该入口。

通过 [WorkerTools](tool-adapter.md#传递调用凭证) 直接调用时，挂载凭证不自动补入请求。未挂载会话时由 [unbound_tool](../../src/agent_org/sandbox/session.py) 返回 `PERMISSION_DENIED`，不能凭另一个会话的 ID 选择后端。已挂载时缺失、失效和跨会话的凭证也由沙箱拒绝。准备写入条件、访问作业编号和执行工具均使用对应调用的凭证。

## 权限与审批

宿主用 `profile_id` 选择 Windows 身份及文件边界，用 `operations` 分别控制五类操作。选定模式后仍要显式开启所需操作。

| 权限模式 | 生效行为 |
| --- | --- |
| `read-only` | 强制将 `fs.write` 设为 `deny`。文件访问和获准启动的 PowerShell 使用低完整性级别（Low）的写受限令牌，不含工作区能力 SID。 |
| `workspace-write` | 给写受限令牌加入该工作区的能力 SID。`write_file` 仅可写入经核实的工作区内的文件。已有文件的独立保护可能继续阻止写入。 |
| `full-access` | 使用宿主 Windows 账户的现有权限。`write_file` 可指向工作区外，仍受操作策略、目标卷事务能力、版本和安全发布检查约束。 |

| 操作 | 默认规则 |
| --- | --- |
| `fs.read`、`fs.write`、`command.run` | 各自默认 `deny`。只读绑定即使配置 `fs.write="allow"` 也禁止文件写入。 |
| `command.input` | 默认跟随 `command.run`。允许启动或逐次审批启动时，可独立设置输入策略。 |
| `command.control` | 当 `command.run` 为 `allow` 或 `ask` 时默认 `allow`，可另行设置。禁止启动时，输入与控制均强制为 `deny`。 |

**命令权限需单独评估。** 文件策略约束文件工具。获准启动的脚本及其子进程按 Windows 令牌和对象权限访问文件，不会逐项请求 `fs.read` 或 `fs.write` 审批。例如只将可写绑定的 `fs.write` 改成 `deny`，仍可能通过已获准的脚本写盘。受限令牌保留账户原有的读取范围，后端不提供工作区外读取隔离或网络隔离。命令还会[继承宿主环境](#命令与作业)。

`cwd` 默认等于工作区，须是已存在的目录。绑定的相对 `cwd` 从工作区解析，文件路径和命令的相对 `cwd` 再从绑定目录解析。绝对路径可另选起点，工作目录本身不限定访问范围。允许或需审批启动时，管理器默认从宿主 `PATH` 中的绝对目录查找 `pwsh.exe`，显式选 `powershell="5.1"` 则使用系统的 Windows PowerShell。可以用 `SandboxManager(..., shell_paths=...)` 指定可信安装路径。执行器和自定义 Host 程序集须位于受管工作区外，所选版本缺失或实测启动失败会导致绑定失败。

**工作区保护。** 建立可写授权时，后端扫描目录，登记并读回访问控制列表（DACL）和强制完整性控制（MIC）的变化，核实父目录删除保护。相同物理工作区可共享授权，另建与已有写授权重叠的父、子工作区授权会触发 `WORKSPACE_OVERLAP`。释放最后一个引用时才撤销该工作区的授权。每次准入检查的是引用和登记状态。重新验证目录或清理时若发现无法核实的外部修改，后端保留隔离或待清理状态，阻止依赖该授权的操作。[授权准备与回收](../../src/agent_org/sandbox/windows_security.py) · [目录安全属性](../../src/agent_org/sandbox/win_grants.py) · [Windows 实机权限用例](../../tests/test_sandbox_process_boundary.py)

**一次性审批。** `allow` 直接放行策略检查，`deny` 拒绝，`ask` 由宿主通过 `Host(approval=...)` 或 `SandboxManager(..., approval=...)` 注入的 `ApprovalPort.decide(request, cancel)` 处理。请求包含项目、事项、Agent、会话及代次、调用号、用途、具体动作 `action`、权限类别 `operation` 和对应目标。应按动作区分同为 `command.control` 的读取输出和取消作业。启动请求还提供原始脚本、执行器与工作目录，脚本的读写集合未知。

仅 `approve_once` 可放行本次操作。拒绝、取消、超时和无可用通道分别返回 `APPROVAL_REJECTED`、`APPROVAL_CANCELLED`、`APPROVAL_TIMEOUT`、`APPROVAL_UNAVAILABLE`。超时后迟到的同意无效，回调实际退出前仍计为在途操作。审批返回后还要复核绑定及授权。

`write_file`、`powershell`、`write_stdin`、`wait_job` 和 `cancel_job` 在审批前登记调用，获准后登记执行意图，执行后保存回执。相同会话、调用号和参数的重试按原记录核对，改动请求会触发 `REQUEST_CONFLICT`。`read_file`、`read_job_output`、`list_jobs` 不走这套调用去重，逐次检查权限和审批。[会话准入](../../src/agent_org/sandbox/session.py) · [调用账本](../../src/agent_org/sandbox/journal.py)

## 沙箱工具与权限操作

下表列出八个依赖绑定的内置工具。未挂载、只读、可写及操作暂不可用时都能列出已启用的定义。只读 Worker 调用 `write_file` 时沙箱返回 `PERMISSION_DENIED`。另一个常驻工具 [`view_image`](../../src/agent_org/harness/capabilities/tools/builtin/common/view_image.py) 挂载后也按 `fs.read` 读取截图，不建立文本文件的写入版本。

表中仅列业务参数。经 `AgentLoop` 发布给模型时，这八个工具都还需要非空的 `purpose`。直接使用宿主适配器时以本次[工具快照](tool-usage.md#worker-的本地工具)为准。模型看到的作业和交互编号是各 Agent 分别分配的正整数，后端使用内部字符串标识。转换与送达见 [Harness 调度说明](background-jobs.md#工具快照与短编号)。

| 工具 | 权限操作 | 业务字段与结果 |
| --- | --- | --- |
| `read_file` | `fs.read` | 必填 `path`，可选 `offset`、`max_bytes`。读取 UTF-8 文本，用返回的字节偏移 `next_offset` 续读。 |
| `write_file` | `fs.write` | 必填 `path`、`content`，提交完整新内容。首次覆盖已有文件时，从偏移 0 一次读完整并确认送达。成功写入会刷新版本，多页拼接不会建立版本。 |
| `powershell` | `command.run` | 必填 `command`、`yield_time_ms`、`timeout_ms`，可选 `cwd`。启用静默观测时可填 `no_change_timeout_seconds`。前台等待到期可凭短作业编号继续查询。 |
| `read_job_output` | `command.control` | 必填 `job_id`，可选非负字符游标 `cursor`。省略时 Harness 从上次确认连续送达的位置续读。旧输出已被淘汰时结果标明缺失区间。 |
| `write_stdin` | `command.input` | 必填 `job_id`、`input`，需要换行时在文本中提供。可用 `interaction_id` 限定正在答复的交互。 |
| `wait_job` | `command.control` | 必填非空、无重复的 `job_ids` 和 `wait_mode`（`any` 或 `all`），可选 `wait_timeout_ms`。本次等待到期后，仍在运行的作业继续执行。 |
| `cancel_job` | `command.control` | 必填 `job_id`。请求停止作业，若进程组退出仍待确认，可继续查询。 |
| `list_jobs` | `command.control` | 无业务参数。列出当前绑定下本 Agent 可访问的作业、命令摘要和交互状态。 |

[内置清单](../../src/agent_org/harness/capabilities/tools/builtin/manifest.json) · [文件工具](../../src/agent_org/harness/capabilities/tools/builtin/filesystem/) · [PowerShell](../../src/agent_org/harness/capabilities/tools/builtin/shell/powershell.py) · [作业工具](../../src/agent_org/harness/capabilities/tools/builtin/jobs/) · [操作接口与权限类别](../../src/agent_org/sandbox/operations.py) · [Worker 绑定与调用](../../src/agent_org/harness/sandbox_tools.py)

## 文件读写

1. **按字节读取。** `read_file` 返回 `exists`、`content`、`complete`、`offset`、`next_offset` 和 `total_bytes`。沿用返回的 `next_offset` 可避开跨页的 UTF-8 多字节字符。偏移落在字符内部会触发 `INVALID_TEXT_ENCODING`，一页装不下下个字符会触发 `PAGE_TOO_SMALL`。末页的 `next_offset` 为 `null`，从非零偏移开始的末页仍是 `complete=false`。
2. **确认完整版本。** 只有从 0 开始的一次完整读取或确认文件不存在，才产生待确认的观测。Harness 核对实际送达的原工具结果后调用 `session.confirm_read(call_id)`。仅有摘要、拼接多页或读取失败均不能建立完整版本。超过 `FILE_READ_MAX_BYTES` 的已有文件无法通过一次 `read_file` 获得首次覆盖所需的版本。[送达确认](../../src/agent_org/harness/sandbox_notifications.py)
3. **固定写入条件。** 批次派发前固定内置 `write_file` 的目标版本。自定义工具可以在函数体内计算路径，因此在批次准备时保留一份本代已确认的版本，实际写入时按沙箱核对的目标查找。同批后续写入不会沿用前一次写入刚产生的版本。未观测或已确认不存在时只允许新建。有版本时在目标锁内核对身份和版本，遇到 `STALE_VERSION` 应重新完整读取。成功写入刷新本会话的观测。每个会话按最近使用顺序限量保留版本，共享后端在最后一个请求退出后回收目标锁。[文件锁、观测与提交回执](../../src/agent_org/sandbox/files.py)
4. **提交单个文件。** 后端固定真实目录链，拒绝设备名、备用数据流、重解析点和多硬链接目标。覆盖在 NTFS 事务的私有视图内写入原文件，保留所有者、DACL 和 MIC。提交后核对对象身份、保护属性及内容。`WRITE_STATE_UNKNOWN` 表示提交或回执仍待核实，旧观测失效，应先读回目标。事务不可用时发布失败。文件锁只协调经过同一后端的写请求，PowerShell 写盘不使用该锁和版本检查。[路径与对象版本](../../src/agent_org/sandbox/win_handles.py) · [Windows 文件发布](../../src/agent_org/sandbox/windows_files.py) · [Microsoft 关于 TxF 可用性的说明](https://learn.microsoft.com/en-us/windows/win32/fileio/deprecation-of-txf)

## 命令与作业

宿主通过[沙箱配置文件](../../config/sandbox.toml)设置 PowerShell 的环境变量继承方式。

```toml
[sandbox.environment]
inherit = "all"
```

`all` 是默认值，也是当前唯一支持的模式。**每个原生作业都继承宿主进程当时的全部环境变量，包括已设置的代理、开发环境变量和 API 密钥。** 三个权限模式和自定义 PowerShell Host 均如此。启动器为每次创建进程重新读取配置，包括绑定探针。缺少整个文件时沿用完整继承，文件存在但字段缺失或值不受支持时，构造启动环境失败。[环境配置读取](../../src/agent_org/harness/configuration.py)

每次正常启动都建立独立的 Windows Job Object。系统 `cmd.exe` 在隐藏控制台中设置 UTF-8 代码页并启动绑定所选的 PowerShell，脚本由 PowerShell 解析。查询、输入、等待和取消都按会话与代次核对归属。取消或超时先请求停止，再核实整个进程组退出。主进程退出后还须核对组内其余进程。启动中、停止中和退出待确认的作业仍占用名额。[作业运行时](../../src/agent_org/sandbox/processes.py) · [Windows 进程组](../../src/agent_org/sandbox/windows_process.py)

下图以受限模式为例，省略启动器。后端限制并发作业数及运行时间，未在 Job Object 上设置 CPU 或内存配额。

![Windows Job Object 管理受管进程及其子进程](../assets/command-jobs/windows-job.png)

### 四类时间参数

| 参数 | 由谁设置 | 到期结果 |
| --- | --- | --- |
| `yield_time_ms` | 启动必填，非负整数毫秒 | 前台等待返回 `yield_timeout`，已启动的作业继续运行。 |
| `timeout_ms` | 启动必填，正整数毫秒 | 从实际启动起计算硬期限，到期请求终止进程组。等待输入和主动暂停期间继续计时。 |
| `no_change_timeout_seconds` | 启用静默观测后，启动时可指定正数秒，省略时取部署配置 | 连续无新增 stdout/stderr 达到阈值时产生 `JOB_NO_OUTPUT`，可使等待以 `no_change_timeout` 返回，进程继续运行。默认开放该字段，默认阈值为 `None`，即未指定时不观测。 |
| `wait_timeout_ms` | 每次等待可选，正整数毫秒，默认取 `JOB_DEFAULT_WAIT_MS` | 返回 `wait_timeout` 和当前快照，保留原作业及其硬期限。 |

例如前台等待 10 秒，作业在第 12 秒产生最后一段输出，静默阈值为 30 秒。从第 15 秒开始等待，若作业与等待仍在继续且没有新输出，第 42 秒就可以因静默返回。同一静默区间使用同一输出代次，新增输出后重新计时。静默本身只说明没有新输出。明确交互、退出、异常或用户中断都可单独解除等待。[计时与唤醒用例](../../tests/test_sandbox_processes.py)

判断作业结果要查看 `status` 和 `exit_code`。`wake_reason` 说明本次等待如何结束，例如 `completed` 表示达到了指定的终态条件，作业本身仍可能是 `failed`、`cancelled` 或 `timed_out`。`state_unknown` 需要继续核实，不能据此重复启动。

![前台等待与后台运行的分支](../assets/command-jobs/foreground.png)

![作业运行、停止与终态](../assets/command-jobs/job-states.png)

### 输出与交互

stdout 和 stderr 持续排空，共享字符游标和有界缓存，两路内容分别返回。按 `next_cursor` 续读，`has_more` 表示当前还有下一页。起点已被淘汰时，`output_truncated` 为真，`missing_range` 记录缺失的半开区间。另看 `output_complete` 判断尾部输出是否收齐。终态作业按保留时长和数量回收，回收后读取输出可能收到 `JOB_NOT_FOUND`。[输出缓冲](../../src/agent_org/sandbox/process_output.py)

默认使用管道。普通程序打印的提示保留为输出，调用方按需在 stdin 文本中提供换行。没有关闭 stdin 或提交 EOF 的工具动作。`input_status="submitted"` 表示已提交，程序是否接受答复需另查。遇到 `INPUT_STATE_UNKNOWN` 时先核实作业，不自动重发。

![进程输入与两路输出](../assets/command-jobs/stdio.png)

结构化 `Read-Host`、`Prompt` 或 `PromptForChoice` 依赖可选的自定义 PowerShell Host。以目标 PowerShell 版本从项目根目录编译 [PSHost 源码](../../src/agent_org/sandbox/process_host.cs)，将程序集放在工作区外已有的受信目录中。运行命令的令牌须能进入工作目录并读取程序集。仅确认宿主账户可访问这两处路径，仍可能在绑定探测时报 `EXECUTOR_UNAVAILABLE`。

```powershell
# 示例使用独立安装目录，选择尚不存在的输出文件。
$trustedAssemblyPath = 'D:\AgentOrg\trusted\AgentOrg.Host.dll'
Add-Type -Path .\src\agent_org\sandbox\process_host.cs -OutputAssembly $trustedAssemblyPath
```

`Host` 构造器未开放 `runtime` 参数。需要此功能时可单独创建管理器，在 `Host(sandbox_directory=None)` 的 Worker 上手动挂载。以下示例使用另一个预先建好的工作区。离开外层 `with` 时由独立管理器销毁示例绑定。

```python
from pathlib import Path

from agent_org.host import Host
from agent_org.sandbox import PermissionProfile, SandboxManager, SessionBinding
from agent_org.sandbox.processes import ProcessRuntime

interactive_binding = SessionBinding(
    project_id="采购",
    task_id="交互复核",
    agent_id="review-1",
    workspace=Path("D:/AgentOrg/work/review"),
    profile_id=PermissionProfile.READ_ONLY,
    operations={"command.run": "allow"},
)
runtime = ProcessRuntime(host_assembly=Path("D:/AgentOrg/trusted/AgentOrg.Host.dll"))
with SandboxManager(Path("D:/AgentOrg/interactive-state"), runtime=runtime) as interactive:
    with Host(sandbox_directory=None) as app:
        worker = app.open_worker(interactive_binding.agent_id)
        attached = interactive.open_session(interactive_binding)
        worker.attach_sandbox(interactive, auth=attached.session_id)
        assert attached.describe()["explicit_interactions"]
```

自定义 Host 使用独立的事件和答复管道。明确交互可附 `interaction_id`，过期或不匹配时拒绝。无效选择会请求重答。该实现拒绝 `SecureString` 和凭据提示，未提供可信凭据输入界面。Harness 仅在 `command.control="allow"` 时自动订阅并核对作业提醒，逐次审批模式下显式的作业查询仍需审批。

## 暂停、重绑与恢复

| 宿主操作 | 进程、权限及恢复状态 |
| --- | --- |
| `session.pause()` | 记录用户主动暂停，停止新准入，解除前台等待，取消待答审批，等待在途操作退出。保留已启动的后台作业及内存文件观测。若返回 `pausing`，待在途操作退出后再次调用，直至确认 `paused`。 |
| `manager.rebind_session(..., request_id=...)` | 要求原绑定已由用户主动暂停，且项目、事项和 Agent 相同。先记录新选择，再核实旧进程组退出并释放旧引用。旧绑定尚待清理时抛出 `CLEANUP_PENDING`，重试同一变更沿用同一标识。新代次保持暂停。 |
| `session.resume()` | 只恢复已经核实且确认为 `paused` 的绑定。重新允许准入，不重放已中断的操作。 |
| `host.close_worker(state)` | 结束该 Worker，卸载工具作用域并关闭本宿主管理的绑定。收到 `CLEANUP_PENDING` 时保留身份，用同一 `state` 重试。外部管理器的绑定由调用方另行关闭。 |
| `manager.close_session(session_id)` | 回收该代作业、引用和文件观测，返回 `closed` 或 `cleanup_pending`。后者须继续核实清理。 |
| `host.close()` 或退出 `with Host(...)` | 宿主收尾时调用 `manager.shutdown()`。停止并核实旧进程组，保留可恢复的绑定和授权引用。 |
| `manager.close()` 或退出 `with SandboxManager(...)` | 销毁该管理器的绑定，释放授权和状态目录所有权。独立管理器需要跨重启接续时应调用 `shutdown()`。 |

例如用户主动暂停报价任务并选择只读复核。旧代已关闭且没有在途调用使用原绑定后，宿主把新代挂回同一 Worker，再为后续步骤获取新快照。旧快照不能借用新凭证。示例保留原来的 `command.run` 策略，PowerShell 仍可在只读令牌下启动。如需仅开放文件读取，可在 `replace` 中同时传入 `operations={"fs.read": "allow"}`。

```python
from dataclasses import replace

if session.pause() == "paused":
    review = manager.rebind_session(
        session.session_id,
        replace(binding, profile_id=PermissionProfile.READ_ONLY),
        request_id="报价员的这次权限变更编号",
    )
    state.attach_sandbox(manager, auth=review.session_id)
    # 宿主保存 review.session_id，等用户明确恢复后再调用 review.resume()。
```

**重启接续。** 新宿主打开同一状态目录后，管理器核实旧进程组、实际工作区身份、执行器及程序集路径和授权引用。核实成功的绑定以 `paused` 状态接续。重启导致的暂停不自动记为用户主动暂停，需要改权时用 `manager.pause_session(saved_id)` 确认用户的暂停操作。

1. 调用 `manager.describe_agent(agent_id)`，核对最新代次、`binding_state`、`session_id` 和 `reason`。重绑失败或尚待清理时，Agent 可显示 `paused` 但没有可用的 `session_id`。新选择已失败时，沿用原前驱会话并用新的变更标识重新选择，不能直接新开绑定恢复执行。
2. 确认返回的会话与宿主保存的派工记录一致后，用 `session = manager.session(saved_id)` 取回已核实的绑定。新宿主调用 `state = host.open_worker(agent_id)` 重建 Worker，再调用 `state.attach_sandbox(manager, auth=session.session_id)`。用户明确恢复后调用 `session.resume()`。传入 `binding=` 会尝试新建绑定，已有绑定时可能触发 `AGENT_ALREADY_BOUND`。
3. 用 `session.receipt(call_id)` 核对原调用。缺乏证据的写入、启动或输入保留待确认状态。重启前的作业和交互短编号失效，待送达的原启动、等待回执可作为历史事实补送。需覆盖已有文件时重新完整读取。

状态目录中的 `sandbox.sqlite3` 保存绑定、授权引用、调用意图和回执、作业名额、退出事实及 Harness 的短编号和投递记录。Windows 句柄、单文件锁、文件观测与作业的实时输出缓存驻内存。[状态库](../../src/agent_org/sandbox/storage.py) · [投递记录](../../src/agent_org/harness/sandbox_delivery.py) · [重启与关闭](../../src/agent_org/sandbox/manager.py)

## 参数与验证入口

下列数值由[统一运行配置](../../src/agent_org/harness/configuration.py)提供。修改这些 Python 配置后重新启动宿主，以便重新装配工具 Schema 和运行时。关闭 `JOB_NO_CHANGE_ENABLED` 会从 `powershell` 的模型参数中移除 `no_change_timeout_seconds`。环境继承模式单独按[沙箱配置](../../config/sandbox.toml)逐次读取。

| 调整内容 | 配置 |
| --- | --- |
| 全局与单会话作业名额 | `MAX_RUNNING_JOBS`、`MAX_JOBS_PER_SESSION` |
| Harness 活跃 Agent 名额与交互提醒间隔 | `MAX_ACTIVE_AGENTS`、`INTERACTION_REMINDER_INTERVAL_ROUNDS` |
| 调用与审批期限 | `JOB_MAX_YIELD_MS`、`JOB_MAX_TIMEOUT_MS`、`JOB_MAX_WAIT_MS`、`JOB_DEFAULT_WAIT_MS`、`APPROVAL_TIMEOUT_SECONDS` |
| 静默与交互输入 | `JOB_NO_CHANGE_ENABLED`、`JOB_DEFAULT_NO_CHANGE_SECONDS`、`JOB_MAX_NO_CHANGE_SECONDS`、`JOB_INTERACTION_MAX_BYTES` |
| 文件与输出预算 | `FILE_READ_PAGE_BYTES`、`FILE_READ_MAX_BYTES`、`FILE_OBSERVATION_MAX_ENTRIES_PER_SESSION`、`JOB_OUTPUT_MAX_CHARS`、`JOB_OUTPUT_PAGE_CHARS`、`JOB_OUTPUT_READ_BYTES`、`JOB_COMMAND_SUMMARY_CHARS` |
| 核实与清理 | `JOB_PROBE_TIMEOUT_MS`、`JOB_CLEANUP_TIMEOUT_SECONDS`、`SESSION_DRAIN_TIMEOUT_SECONDS`、`FILE_LOCK_CANCEL_CHECK_SECONDS`、`JOB_COMPLETED_MAX_ENTRIES`、`JOB_COMPLETED_TTL_SECONDS`、`SANDBOX_DB_BUSY_TIMEOUT_SECONDS` |

运行命令、环境要求和分项用例见[Windows 沙箱测试](../../tests/README.md#windows-沙箱)。
