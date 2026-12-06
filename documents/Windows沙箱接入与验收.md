# Windows 沙箱接入与验收

宿主通过 `SandboxManager` 建立每个 Agent 的权限边界。Worker 和入站 MCP 复用同一套工具适配器和权限判断。部署需要 Windows、项目 Python 依赖，以及宿主拥有的专用工作区。受管文件的原子写入使用本地 NTFS 的事务能力，绑定写权限时会探测所在卷。读取范围以账户权限为上限，三种模式均未提供整机或网络隔离。[管理入口](../src/agent_org/sandbox/manager.py) · [主设计](Windows本机沙箱设计报告.md) · [边界设计](AgentOrg_沙箱权限边界补充设计报告.md)

## 建立绑定

下面的目录由宿主预先建立。状态目录与工作区分开，同一状态目录由一个宿主实例持有。不同 Worker 通过这个实例共享文件锁和作业名额。

```python
from pathlib import Path

from agent_org.harness.tools.adapter import ToolAdapter
from agent_org.sandbox import PermissionProfile, SandboxManager, SessionBinding

manager = SandboxManager(Path("D:/AgentOrg/host-state"))
backends = manager.list_backends()
profiles = manager.list_profiles("windows-native")
binding = SessionBinding(
    project_id="采购",
    task_id="报价复核",
    agent_id="报价员",
    workspace=Path("D:/AgentOrg/work/quotes"),
    profile_id=PermissionProfile.WORKSPACE_WRITE,
    operations={"fs.read": "allow", "fs.write": "allow", "command.run": "allow"},
)
session = manager.open_session(binding, request_id="报价复核的派工编号")
description = manager.describe_session(session.session_id)
adapter = ToolAdapter()
adapter.bind_sandbox(session)
```

宿主保存 `session.session_id`。将该适配器传给既有 `ConversationSession.run` 即可接入 Worker。入站 MCP 另建绑定和适配器，再调用 `adapter.bind_sandbox(session, publish_to_mcp=True)` 和 `AdapterMCPServer(adapter).run_stdio()`。设置页可以使用 `list_backends`、`list_profiles` 返回的名称、可用状态和原因。模型只收到本轮启用工具和对应权限描述。[Worker 会话](../src/agent_org/harness/session.py) · [工具适配器](../src/agent_org/harness/tools/adapter.py)

| 宿主设置 | 生效行为 |
| --- | --- |
| `read-only` | 受管文件禁止写入。获准启动的 PowerShell 使用不含工作区能力 SID 的 Low 写受限主令牌。 |
| `workspace-write` | 只在已验证的受管目录授予该工作区独有的能力 SID，核对 MIC 和父目录删除保护。同工作区的多个绑定共享授权引用。 |
| `full-access` | 显式选择后使用当前宿主账户。文件工具仍执行目标、版本和安全发布检查。 |
| `allow / deny / ask` | 分别控制文件读写、启动、输入和管理作业。`ask` 通过注入的 `ApprovalPort.decide(request, cancel)` 等待宿主决定，只有 `approve_once` 消费一次准入。拒绝、超时或缺少通道有独立错误码。 |

`cwd` 只指定相对路径的起点。宿主应选择独立的本机工作目录，并让宿主账户对它有管理权限。安全描述符、真实目录身份、卷能力或命令探针无法核实时，绑定会报告原因。PowerShell 默认为 7，宿主可在绑定上显式选择 `powershell="5.1"` 或为管理器提供可信安装路径。[令牌与授权](../src/agent_org/sandbox/windows_security.py)

## 文件与命令

- `read_file` 把内容、完整标记及后续偏移交给调用方。Harness 核对实际模型请求中的完整回执，再登记版本。入站 stdio 在对应回复成功刷出后确认交付。未完整观测的目标只允许原子新建，已存在的目标遇版本冲突需重读。
- 受管写入在固定的真实目录链中核对目标与有效权限，拒绝重解析点及多硬链接目标。覆盖使用事务私有视图更新原文件的内容，保留其所有者、安全描述符及 MIC。系统提交与回执分开核实，结果未知不会触发自动重写。TxF 的可用性依赖卷及 Windows 部署。[文件后端](../src/agent_org/sandbox/windows_files.py) · [Microsoft 关于 TxF 可用性的说明](https://learn.microsoft.com/en-us/windows/win32/fileio/deprecation-of-txf)
- 每次 `powershell` 必填 `yield_time_ms` 与 `timeout_ms`。前者到期返回原作业，后者从实际启动计时并终止整个受管组。`no_change_timeout_seconds` 只观测 stdout/stderr 新增字节。`wait_timeout_ms` 仅影响这一次等待。输出按有界字符缓存分页，旧页被淘汰时返回缺失区间。
- 每个作业有独立的 Job Object 和隐藏控制台。系统启动器在绑定令牌和 Job 内设置该控制台的 UTF-8 代码页，再启动指定 PowerShell。脚本文本通过 Unicode 传给 PowerShell。取消与硬超时分别报告停止请求和 Windows 确认的进程组退出。普通文本提示保留为程序输出。
- 需要结构化 `Read-Host`、`Prompt` 或 `PromptForChoice` 时，部署者可用目标 PowerShell 版本编译自定义 Host，将其安装在受管工作区以外的受信目录，再注入 `ProcessRuntime(host_assembly=assembly_path)`。绑定使用同一个后端进行真实探测。密码及凭据输入要求可信用户界面。[PSHost 源码](../src/agent_org/sandbox/process_host.cs) · [命令设计](AgentOrg_后台命令执行与交互调度设计.md)

```powershell
# 在与目标运行时相同的 PowerShell 版本中执行，目标路径由部署者提供。
Add-Type -Path .\src\agent_org\sandbox\process_host.cs -OutputAssembly $trustedAssemblyPath
```

## 暂停、重绑与恢复

`conversation.interject(text)` 将用户补充投递给所属 Agent，并唤醒前台等待。`session.pause()` 阻止新派发、等待在途调用退出，已启动的命令仍受原硬期限约束。返回 `pausing` 时可再次查询或确认暂停。已主动暂停后，宿主可按同一次变更标识重试重绑。

```python
from dataclasses import replace

session.pause()
review = manager.rebind_session(
    session.session_id,
    replace(binding, profile_id=PermissionProfile.READ_ONLY),
    request_id="报价员的这次权限变更编号",
)
adapter.bind_sandbox(review)
review.resume()  # 宿主收到用户主动恢复后执行
```

普通暂停保留作业和文件观测。重绑先核实旧进程组退出并释放旧授权，再发布暂停的新代次。续聊时，用户本次输入在前，宿主附加的原调用回执在后。同一历史中的短编号递增，旧引用无法操作新作业。Agent 等待作业或审批时释放执行名额，正在后台执行的命令继续占用作业名额。[Harness 调度设计](Harness后台作业调度与交互管理设计.md)

销毁事项时调用 `manager.close_session(session_id)`，确认返回 `closed`。宿主计划重启并保留会话时调用 `manager.shutdown()`。新进程打开同一状态目录后核实原作业、授权和绑定，以暂停状态继续。用 `manager.describe_agent(agent_id)` 查看未完成的重绑，再以 `manager.session(saved_id)` 取回已核实的会话。

基础持久化使用状态目录内的 `sandbox.sqlite3`。库中保存绑定代次、授权增量及引用、调用意图、作业退出事实、短编号和投递确认。Windows 句柄、锁、文件观测与作业输出缓存驻内存，待续聊回执保留必要的有界输出。输入正文和完整读取的工作文件不会作为操作意图保存。部署者负责保护宿主状态目录。长期归档及保留期限另行讨论。[状态库](../src/agent_org/sandbox/storage.py)

## 参数与验证入口

所有下列运行数值在[统一运行配置](../src/agent_org/harness/configuration.py)定义。工具定义与执行器读取同一份约束。修改部署配置后重新启动宿主，按新配置绑定会话。

| 调整内容 | 配置 |
| --- | --- |
| Agent 与作业并发 | `MAX_ACTIVE_AGENTS`、`MAX_RUNNING_JOBS`、`MAX_JOBS_PER_SESSION` |
| 调用期限与等待 | `JOB_MAX_YIELD_MS`、`JOB_MAX_TIMEOUT_MS`、`JOB_MAX_WAIT_MS`、`JOB_DEFAULT_WAIT_MS`、`APPROVAL_TIMEOUT_SECONDS` |
| 静默和明确交互 | `JOB_NO_CHANGE_ENABLED`、`JOB_DEFAULT_NO_CHANGE_SECONDS`、`JOB_MAX_NO_CHANGE_SECONDS`、`INTERACTION_REMINDER_INTERVAL_ROUNDS`、`JOB_INTERACTION_MAX_BYTES` |
| 文件与输出预算 | `FILE_READ_PAGE_BYTES`、`FILE_READ_MAX_BYTES`、`FILE_OBSERVATION_MAX_ENTRIES_PER_SESSION`、`JOB_OUTPUT_MAX_CHARS`、`JOB_OUTPUT_PAGE_CHARS`、`JOB_OUTPUT_READ_BYTES`、`JOB_COMMAND_SUMMARY_CHARS` |
| 核实与清理 | `JOB_PROBE_TIMEOUT_MS`、`JOB_CLEANUP_TIMEOUT_SECONDS`、`SESSION_DRAIN_TIMEOUT_SECONDS`、`FILE_LOCK_CANCEL_CHECK_SECONDS`、`JOB_COMPLETED_MAX_ENTRIES`、`JOB_COMPLETED_TTL_SECONDS`、`SANDBOX_DB_BUSY_TIMEOUT_SECONDS` |

在已安装[项目依赖](../src/agent_org/harness/requirements.txt)的 Windows 环境中运行下面的回归。实机用例只在新建的临时工作区设置 ACL、运行命令及编译测试程序集。模型和业务往来使用固定回放或本机模拟接口。

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python -s -m unittest discover -s tests -v
```

固定协议回放包含读取报价、条件保存、启动检查和续读输出四个动作。测试特意让第一次启动缺少硬期限，四个动作中三个首次参数合法，修正一次后完成，实际重复启动为零。一次测量中六个模拟模型请求累计携带 8,147 字节的 UTF-8 消息，含工具定义的 HTTP 正文合计 47,519 字节，端到端约 0.52 秒。该数值描述固定输入的协议开销，权限拒绝由独立用例统计。

[管理和重启](../tests/test_sandbox_manager.py) · [文件权限和提交](../tests/test_sandbox_files.py) · [作业与故障注入](../tests/test_sandbox_processes.py) · [Windows 权限矩阵](../tests/test_sandbox_process_boundary.py) · [模型工具投递与回放](../tests/test_sandbox_harness.py) · [原生 PSHost 到 Harness 的联调](../tests/test_sandbox_harness_native.py)
