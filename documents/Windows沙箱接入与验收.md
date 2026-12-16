# Windows 沙箱接入与验收

Windows 本机后端以一个 `SandboxManager` 管理宿主状态目录，为每个绑定执行文件与命令权限检查。本文涵盖后端向宿主提供的接口、沙箱工具与验收场景。Worker 如何接收作业通知见[Harness 后台作业调度](Harness后台作业调度与交互管理设计.md)。

[建立绑定](#建立绑定) · [权限与审批](#权限与审批) · [沙箱工具](#沙箱工具与权限操作) · [文件读写](#文件读写) · [命令与作业](#命令与作业) · [暂停、重绑与恢复](#暂停重绑与恢复) · [参数与验证入口](#参数与验证入口)

## 建立绑定

部署需要 Windows、[项目 Python 依赖](../src/agent_org/harness/requirements.txt)和宿主预先建立的专用工作区。受管文件写入依赖本地 NTFS 的事务能力，在绑定写权限时探测。状态目录与工作区分开，同一状态目录由一个宿主实例持有，使多个绑定能共享文件锁、授权引用和作业名额。[管理入口](../src/agent_org/sandbox/manager.py)

```python
from pathlib import Path

from agent_org.host import Host
from agent_org.sandbox import PermissionProfile, SessionBinding

host = Host(sandbox_directory=Path("D:/AgentOrg/host-state"))
manager = host.sandbox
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
```

宿主以稳定执行主体 ID 打开 `state = host.open_worker(binding.agent_id)`，用 `state.attach_sandbox(manager, auth=session.session_id)` 挂载本代绑定。各 Worker 共用工具定义，沙箱工具逐次取得所属 Worker 的可信凭证。宿主为同一次派工复用 `request_id`。`list_backends()` 返回后端可用状态和原因；`list_profiles("windows-native")` 返回各模式的适用范围和探测状态。实际工作区、目录安全属性、文件事务及所选命令执行器在建立绑定时核实。`describe_session` 返回绑定代次、实际操作权限、状态和原因。[绑定与权限契约](../src/agent_org/sandbox/contracts.py)

## 权限与审批

| 宿主设置 | 生效行为 |
| --- | --- |
| `read-only` | 受管文件禁止写入。获准启动的 PowerShell 使用不含工作区能力 SID 的 Low 写受限主令牌。 |
| `workspace-write` | 只在已验证的受管目录授予该工作区独有的能力 SID，核对 MIC 和父目录删除保护。同工作区的多个绑定共享授权引用。 |
| `full-access` | 显式选择后使用当前宿主账户。文件工具仍执行目标、版本和安全发布检查。 |
| `allow / deny / ask` | 分别控制文件读写、启动、输入和管理作业。`ask` 通过注入的 `ApprovalPort.decide(request, cancel)` 等待宿主决定，只有 `approve_once` 消费一次准入。拒绝、超时或缺少通道有独立错误码。 |

`cwd` 只指定相对路径的起点。宿主应选择独立的本机工作目录，并让宿主账户对它有管理权限。安全描述符、真实目录身份、卷能力或命令探针无法核实时，绑定会报告原因。PowerShell 默认为 7，宿主可在绑定上显式选择 `powershell="5.1"` 或为管理器提供可信安装路径。[令牌与授权](../src/agent_org/sandbox/windows_security.py)

`fs.read`、`fs.write`、`command.run` 默认拒绝，`read-only` 始终拒绝文件写入。关闭命令启动时，命令输入和管理也一并关闭。允许或需要审批才能启动时，`command.control` 默认允许，`command.input` 默认跟随启动策略，两者都可由宿主显式指定。绑定的有效范围仍受 Windows 账户权限约束；受限令牌保留账户原有的读权限，网络和工作区外读取隔离属于其他部署要求。[生效规则](../src/agent_org/sandbox/contracts.py)

- **工作区保护。** 受限主令牌与工作区能力 SID 控制可写范围，强制完整性控制（MIC）和目录删除权限保护已有文件及其名称。同一工作区的绑定共享授权引用。宿主登记并读回权限增量，释放最后一个引用时才撤销该工作区的授权。发现外部 ACL 变更、授权归属或清理结果无法核实时，后端阻止依赖该边界的绑定继续操作。[授权准备与回收](../src/agent_org/sandbox/windows_security.py) · [目录安全属性](../src/agent_org/sandbox/win_grants.py)
- **一次性审批。** `ask` 由宿主注入的审批通道处理。请求附带项目、事项、Agent、会话代次、调用号、具体动作 `action`、权限类别 `operation` 和实际目标；命令审批同时展示原始脚本与工作目录。任意脚本的读写集合可能未知。审批返回后再次核对当前绑定，登记准入意图，再执行操作。同一次调用重试时按账本核实原结果。[会话准入](../src/agent_org/sandbox/session.py) · [调用账本](../src/agent_org/sandbox/journal.py)

早期受限令牌原型在 Windows build 26100 的两个指定 DACL 的临时目录中测试过 PowerShell 7.6.9 和 Windows PowerShell 5.1。两种受限令牌都可读取两个目录；加入工作区 SID 后可写工作区，相邻目录仍拒绝写入。当前实现新增的 MIC、删除保护和降权行为另有[Windows 实机权限用例](../tests/test_sandbox_process_boundary.py)。

## 沙箱工具与权限操作

下表列出该后端提供的八个工具及其业务字段。宿主按插件选择发布工具，沙箱逐次验证凭证与操作权限。只读 Worker 发起写入会收到 `PERMISSION_DENIED`。公共调用字段由[工具适配器](工具使用说明.md#worker-的本地工具)提供。作业和交互在 Worker 界面中显示为所属 Agent 的短整数编号，转换与送达见[Harness 调度说明](Harness后台作业调度与交互管理设计.md#工具快照与短编号)。

| 工具 | 权限操作 | 业务字段与结果 |
| --- | --- | --- |
| `read_file` | `fs.read` | 必填 `path`，可选 `offset`、`max_bytes`。读取 UTF-8 文本，用返回的字节偏移 `next_offset` 续读。 |
| `write_file` | `fs.write` | 必填 `path`、`content`，提交完整新内容。首次覆盖已有文件时，从偏移 0 一次读完整并确认送达。成功写入会刷新版本，多页拼接不会建立版本。 |
| `powershell` | `command.run` | 必填 `command`、`yield_time_ms`、`timeout_ms`，可选 `cwd`。启用静默观测时可填 `no_change_timeout_seconds`。前台等待到期可凭短作业编号继续查询。 |
| `read_job_output` | `command.control` | 必填 `job_id`，可选字符游标 `cursor`。省略时从上次确认送达的位置续读；旧输出已被淘汰时结果标明缺失区间。 |
| `write_stdin` | `command.input` | 必填 `job_id`、`input`，需要换行时在文本中提供。可用 `interaction_id` 限定正在答复的交互。 |
| `wait_job` | `command.control` | 必填非空、无重复的 `job_ids` 和 `wait_mode`（`any` 或 `all`），可选 `wait_timeout_ms`。本次等待到期后，仍在运行的作业继续执行。 |
| `cancel_job` | `command.control` | 必填 `job_id`。请求停止作业，若进程组退出仍待确认，可继续查询。 |
| `list_jobs` | `command.control` | 无业务参数。列出当前绑定下本 Agent 可访问的作业、命令摘要和交互状态。 |

[内置清单](../src/agent_org/harness/capabilities/tools/builtin/manifest.json) · [文件工具](../src/agent_org/harness/capabilities/tools/builtin/filesystem/) · [PowerShell](../src/agent_org/harness/capabilities/tools/builtin/shell/powershell.py) · [作业工具](../src/agent_org/harness/capabilities/tools/builtin/jobs/) · [操作权限映射](../src/agent_org/sandbox/session.py)

## 文件读写

1. **读取。** 按字节分页读取 UTF-8 文本，返回 `exists`、`content`、`complete` 和 `next_offset`。使用返回的偏移可避开跨页的多字节字符。只有从 0 开始的一次完整读取或已确认的文件缺失会生成待确认观测；上层确认交付后调用 `confirm_read(call_id)`。局部读取和读取失败均不能替代完整版本。
2. **写入条件。** 无可用版本时仅可新建；有版本时才能条件覆盖。版本由宿主保存。写入方在同一目标锁内核对身份和版本，遇到 `STALE_VERSION` 应重新完整读取。成功写入刷新本会话的观测。观测表按会话和最近使用顺序限量保留，锁表由共享后端按目标引用计数，在最后一个请求退出后回收。[文件锁、观测与提交回执](../src/agent_org/sandbox/files.py)
3. **提交。** 文件后端固定真实目录链，拒绝不支持的重解析点和多硬链接目标。新建使用仅新建条件；覆盖在 NTFS 事务的私有视图内写入原文件，保留所有者、DACL 和 MIC。提交后核对对象身份、保护属性及内容。`WRITE_STATE_UNKNOWN` 表示提交或回执仍待核实，旧观测失效，应先读回目标。文件锁只协调经过同一后端的请求，当前文件发布的事务范围是单一目标。通过 PowerShell 写盘时由 Windows 权限控制，文件后端无法为脚本提供版本检查。[Windows 文件发布](../src/agent_org/sandbox/windows_files.py) · [Microsoft 关于 TxF 可用性的说明](https://learn.microsoft.com/en-us/windows/win32/fileio/deprecation-of-txf)

## 命令与作业

宿主通过[沙箱配置文件](../config/sandbox.toml)设置 PowerShell 的环境变量继承方式。

```toml
[sandbox.environment]
inherit = "all"
```

`all` 是默认值，也是当前唯一支持的模式。每个作业启动时复制宿主进程当时的全部环境变量，包括宿主已经设置的代理、开发环境变量和 API 密钥。此设置适用于全部 Windows 权限模式和自定义 PowerShell Host。修改配置在下次启动作业时生效。旧部署缺少此文件时沿用完整继承；已提供的配置缺少该字段或填写其他值时，启动会报错。

每次启动产生一个会话所属的内部作业和独立的 Windows Job Object。运行时使用绑定选定的令牌、PowerShell 和工作目录，隐藏控制台并收集 UTF-8 输出。查询、输入、等待和取消都按会话与代次核对作业归属。取消或超时先请求停止，再核实整个进程组退出；主进程退出后还须核对组内其余进程。退出待确认期间继续占用作业名额。[作业运行时](../src/agent_org/sandbox/processes.py) · [Windows 进程组](../src/agent_org/sandbox/windows_process.py)

![Windows Job Object 管理受管进程及其子进程](assets/command-jobs/windows-job.png)

### 四类时间参数

| 参数 | 由谁设置 | 到期结果 |
| --- | --- | --- |
| `yield_time_ms` | 每次启动必填，毫秒，可为 0 | 结束前台等待，已启动的作业继续运行。 |
| `timeout_ms` | 每次启动必填，正数毫秒 | 从实际启动起计算硬期限，请求终止进程组。等待输入和主动暂停期间继续计时。 |
| `no_change_timeout_seconds` | 启用静默观测后，每次启动可指定正数秒；省略时取部署配置 | 连续无新增 stdout/stderr 达到阈值时产生 `JOB_NO_OUTPUT`，进程继续运行。未配置阈值时关闭观测。 |
| `wait_timeout_ms` | 每次等待可选，默认取配置中的有限毫秒数 | 返回 `wait_timeout` 和当前快照，保留原作业及其硬期限。 |

例如前台等待 10 秒，作业在第 12 秒产生最后一段输出，静默阈值为 30 秒。从第 15 秒开始等待时，只要作业仍在运行且没有新输出，第 42 秒就可以因静默返回。同一静默区间使用同一输出代次；新增输出后重新计时。静默本身只说明没有新输出。明确交互、退出、异常或用户中断都可单独解除等待。[计时与唤醒用例](../tests/test_sandbox_processes.py)

![前台等待与后台运行的分支](assets/command-jobs/foreground.png)
![作业运行、停止与终态](assets/command-jobs/job-states.png)

### 输出与交互

stdout 和 stderr 持续排空，共享字符游标和有界缓存，两路内容分别返回。按 `next_cursor` 续读，`has_more` 表示还有下一页；缓存已淘汰的半开区间记录在 `missing_range`。作业终态与尾部输出是否完整分别报告。普通程序的提示保留为输出，原始 stdin 文本按提交内容写入，调用方自行提供换行。已发送但回执未知的输入不能自动重发。当前输入接口没有关闭 stdin 或提交 EOF 的动作。[输出缓冲](../src/agent_org/sandbox/process_output.py)

![进程输入与两路输出](assets/command-jobs/stdio.png)

需要结构化 `Read-Host`、`Prompt` 或 `PromptForChoice` 时，部署者可用目标 PowerShell 版本编译自定义 Host，将其安装在受管工作区以外的受信目录，再注入 `ProcessRuntime(host_assembly=assembly_path)`。绑定使用同一个后端进行真实探测。密码及凭据输入要求可信用户界面。[PSHost 源码](../src/agent_org/sandbox/process_host.cs)

```powershell
# 在与目标运行时相同的 PowerShell 版本中执行，目标路径由部署者提供。
Add-Type -Path .\src\agent_org\sandbox\process_host.cs -OutputAssembly $trustedAssemblyPath
```

## 暂停、重绑与恢复

| 宿主操作 | 进程、权限及恢复状态 |
| --- | --- |
| `session.pause()` | 停止新准入，取消等待与待答审批，等待在途操作退出。普通暂停保留已启动的后台作业及文件观测。返回 `pausing` 时仍在收尾；只有确认 `paused` 后才可变更权限。 |
| `manager.rebind_session(..., request_id=...)` | 必须属于同一项目、事项和 Agent。先记录新的权限选择，再核实旧进程组退出并释放旧引用。旧绑定尚待清理时返回 `CLEANUP_PENDING`。同一变更重试沿用同一标识；新代次保持暂停，需用户主动恢复。 |
| `manager.close_session(session_id)` | 销毁绑定并回收其作业及授权，检查结果为 `closed`。 |
| `manager.shutdown()` | 计划重启时保留绑定记录，停止并核实旧进程组。新宿主打开同一状态目录，按已保存的身份、执行器和授权重新核实，以暂停状态接续。 |

```python
from dataclasses import replace

if session.pause() == "paused":
    review = manager.rebind_session(
        session.session_id,
        replace(binding, profile_id=PermissionProfile.READ_ONLY),
        request_id="报价员的这次权限变更编号",
    )
    # 宿主保存 review.session_id；用户明确恢复后调用 review.resume()。
```

重启后用 `manager.describe_agent(agent_id)` 查看原事项的绑定代次、状态及失败原因，用 `manager.session(saved_id)` 取回已核实的会话。状态目录中的 `sandbox.sqlite3` 保存绑定、授权引用、调用意图、作业名额和退出事实；Windows 句柄、单文件锁、文件观测与完整输出缓存驻内存。宿主先按原调用号核对持久回执，缺乏证据的写入、启动或输入保留待确认状态。[状态库](../src/agent_org/sandbox/storage.py) · [重启与关闭](../src/agent_org/sandbox/manager.py)

## 参数与验证入口

下列数值由[统一运行配置](../src/agent_org/harness/configuration.py)提供。修改部署配置后重新启动宿主。

| 调整内容 | 配置 |
| --- | --- |
| 全局与单会话作业名额 | `MAX_RUNNING_JOBS`、`MAX_JOBS_PER_SESSION` |
| 调用与审批期限 | `JOB_MAX_YIELD_MS`、`JOB_MAX_TIMEOUT_MS`、`JOB_MAX_WAIT_MS`、`JOB_DEFAULT_WAIT_MS`、`APPROVAL_TIMEOUT_SECONDS` |
| 静默与交互输入 | `JOB_NO_CHANGE_ENABLED`、`JOB_DEFAULT_NO_CHANGE_SECONDS`、`JOB_MAX_NO_CHANGE_SECONDS`、`JOB_INTERACTION_MAX_BYTES` |
| 文件与输出预算 | `FILE_READ_PAGE_BYTES`、`FILE_READ_MAX_BYTES`、`FILE_OBSERVATION_MAX_ENTRIES_PER_SESSION`、`JOB_OUTPUT_MAX_CHARS`、`JOB_OUTPUT_PAGE_CHARS`、`JOB_OUTPUT_READ_BYTES`、`JOB_COMMAND_SUMMARY_CHARS` |
| 核实与清理 | `JOB_PROBE_TIMEOUT_MS`、`JOB_CLEANUP_TIMEOUT_SECONDS`、`SESSION_DRAIN_TIMEOUT_SECONDS`、`FILE_LOCK_CANCEL_CHECK_SECONDS`、`JOB_COMPLETED_MAX_ENTRIES`、`JOB_COMPLETED_TTL_SECONDS`、`SANDBOX_DB_BUSY_TIMEOUT_SECONDS` |

在已安装项目依赖的 Windows 环境中，从根目录运行回归。实机用例在临时工作区设置 ACL、启动命令和编译测试程序集。

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python -s -m unittest discover -s tests -p "test_sandbox*.py" -v
```

| 要验证的边界 | 隔离用例 |
| --- | --- |
| 只读、工作区可写与完全访问，降权后对原文件的保护，跨工作区删除拒绝 | [Windows 进程权限矩阵](../tests/test_sandbox_process_boundary.py) |
| 完整与部分读取、两会话竞争写入、链接和目录变化、事务结果未知、授权补偿与清理 | [文件与授权回归](../tests/test_sandbox_files.py) |
| 输入、输出续读、明确交互、静默、超时、取消及进程组退出待确认 | [进程与故障注入](../tests/test_sandbox_processes.py) |
| 一次性审批、重绑失败、正常与异常重启、其他会话继续执行 | [管理器与恢复回归](../tests/test_sandbox_manager.py) |
