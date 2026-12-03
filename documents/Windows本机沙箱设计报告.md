# Agent-org Windows 本机沙箱设计报告

**建议首版由宿主提供一个 Windows 本机执行服务。** Worker 通过这个服务读写文件、运行 PowerShell。宿主可以按 Agent 决定某次操作直接执行、拒绝或交给用户审批。默认策略放行已接入的能力，部署时无需配置审批界面、容器、WSL 或新的 Windows 账户。本文是设计提案。

这里的「本机」指运行执行服务的那台 Windows 机器。工作目录由宿主绑定，子进程使用宿主当前的 Windows 安全上下文。文件能否打开、系统服务能否操作，最终仍由 Windows 判定。如果宿主本身以管理员身份运行，本方案也不会自动降权。这个后端应对外报告「本机执行，无操作系统级隔离」。[Windows 访问令牌](https://learn.microsoft.com/en-us/windows/win32/secauthz/access-tokens)

## 两个已有项目中值得沿用的做法

| 查看的实际路径 | 已有实现 | 对 Windows 初版的取舍 |
| --- | --- | --- |
| 旧项目 WSL 的环境绑定 | 宿主通过 `EnvironmentController.prepare` 选择插件并保存本次运行的 `EnvironmentSpec`。恢复时按原绑定找到后端，WSL 插件向实际运行环境查询状态并核对策略。旧项目的 `windows-native` 插件在 `probe()` 中明确返回不可用。[环境控制器](../../Penetration_agent/project/src/penetration_agent/harness/environments/controller.py) · [WSL 插件](../../Penetration_agent/project/src/penetration_agent/harness/environments/plugins/wsl.py) · [Windows 占位实现](../../Penetration_agent/project/src/penetration_agent/harness/environments/plugins/native.py) | 沿用宿主选后端、按会话绑定、恢复时核对能力的做法。为本项目写一个本机后端，不把旧插件改名当作实现。 |
| 旧项目 WSL 的文件视图和发布 | 准备运行时，宿主按 Agent 视图筛选项目快照。WSL 内的 `viewfs` 在工作区的打开、读、写和重命名等操作上检查权限。可写工作区发布检查点时会核对宿主文件基线，遇到用户已改动的文件会报冲突。另有 `capture_and_lock(submission_id, paths)` 用于固定送审材料。[快照准备](../../Penetration_agent/project/src/penetration_agent/harness/sandbox/runner.py) · [文件访问检查](../../Penetration_agent/project/src/penetration_agent/harness/sandbox/native/viewfs.c) · [版本发布与送审锁](../../Penetration_agent/project/src/penetration_agent/harness/workspace/workspace_versions.py) | Windows 首版直接读写本地文件。保留文件服务、基线检查的接口。用本机文件工具时无需复制项目、同步两套视图或长时间锁住送审材料。 |
| 旧项目 WSL 的命令生命周期 | `RuntimeServices` 绑定本次运行的作业服务。`ExecutionClient` 持有宿主分配的 owner，读取和停止作业都受归属约束。关闭时先请求取消，再查询作业是否实际结束。传输失败可能意味着命令已经执行。[运行时服务](../../Penetration_agent/project/src/penetration_agent/harness/tools/runtime_services.py) · [命令客户端](../../Penetration_agent/project/src/penetration_agent/harness/environments/plugins/wsl_client.py) · [作业归属检查](../../Penetration_agent/project/src/penetration_agent/harness/sandbox/native/execution_service.py) | 保留命令归属、取消和结果不确定的语义。执行器换成本机 PowerShell，省去跨 WSL 的 RPC 和常驻作业服务。 |
| DSH 的文件、命令与审批 | 文件工具通过文件系统接口提交修改，本地文件系统按目标路径排队并可校验预期版本。PowerShell 有独立的本机执行器，工具层在需要扩大授权时调用审批服务，受限执行器再接平台隔离后端。[文件接口](../../Penetration_agent/deepseek_harness/packages/fs/fs/src/index.ts) · [本地写入](../../Penetration_agent/deepseek_harness/packages/fs/fs-local/src/index.ts) · [本机 PowerShell](../../Penetration_agent/deepseek_harness/packages/shell/pwsh-local/src/index.ts) · [命令审批入口](../../Penetration_agent/deepseek_harness/packages/shell/tool-pwsh/src/index.ts) | 文件和命令分别实现，共用一次调用的权限判断。以后加受限 Windows 执行器或其他环境时，保留工具的名称、参数和结果。 |

## 宿主、工具和沙箱的分工

```text
Worker / 已获授权的入站 MCP 客户端
  → 会话 ToolAdapter（工具选择、参数校验、调度）
  → 根目录 tools/ 中的文件工具或 PowerShell 工具
  → 宿主绑定的 SandboxSession
      → PermissionPolicy 判断本次操作
          allow → 调用对应后端
          deny  → 返回拒绝原因
          ask   → 宿主 ApprovalPort 决定是否放行一次
      → Windows 文件后端 / PowerShell 执行器
```

**会话身份由宿主提供。** 宿主绑定项目、事项、Agent、会话、工作目录和后端。工具适配器在实际分发时提供本次调用标识，沙箱在这个上下文中执行。模型只填路径、文本、命令等业务参数。`purpose` 可用于解释调用意图，权限判断以宿主身份和实际操作为准。

建议把沙箱契约、本机后端放在 `src/agent_org/sandbox/`，文件工具和命令工具及其插件清单放在根目录 `tools/`。宿主只在绑定了沙箱的会话中，用现有 `ToolAdapter.register_plugin()` 注册这些工具，并通过 `add_cleanup(..., interrupt=...)` 接入中断。当前适配器的 `runtime_services` 和 `sandbox_broker` 还会改变 common 插件和可选 Skill 的加载范围，因此建议显式绑定新工具，避免给这两个旧参数赋值时顺带改变已有会话。[工具适配器](../src/agent_org/harness/tools/adapter.py) · [现有工具清单](../tools/common/plugin.json)

Worker 继续走内部调用。入站 MCP 如需发布本机命令，由宿主给该连接单独绑定身份、工作区和工具选择，调用同一个沙箱入口。出站第三方 MCP 服务在对方环境里执行，本机文件策略无法约束它的读写。[入站 MCP 实现](../src/agent_org/harness/mcp/server.py) · [MCP 客户端接入方案](MCP客户端接入方案.md)

已有读文件的工具也要沿实际入口接入。例如 `view_image` 先校验截图，模型发送图片和 MCP 返回图片时还会读取内容。接入文件服务时应覆盖这些读取点，并沿用当前运行的截图目录和图片限制。[截图工具](../tools/common/view_image.py) · [模型截图输入](../src/agent_org/harness/model/screenshot_inputs.py)

## 首版接口

以下是建议的宿主接口。首版可以用普通 Python 对象和回调装配，无需插件市场、单独进程或通用 RPC。

| 接口 | 首版行为 | 替换或扩展的位置 |
| --- | --- | --- |
| `open_session(binding) → SandboxSession` | 绑定身份和默认目录，报告实际可用的能力、PowerShell 可执行文件及隔离级别。宿主把会话传给可信工具。 | 将来按同一绑定创建 WSL、远端或受限 Windows 会话。需要的能力不可用时向宿主报告。 |
| `files.read(path) → FileRead` | 读取普通文件，返回内容及不透明版本标记。工具层负责文本编码或将二进制内容交给相应消费者。 | 将来替换存储、限定可读目录或增加按范围读取。 |
| `files.write(path, data, condition) → FileChange` | 受理仅新建、匹配旧版本后替换、直接写入三种明确意图，返回实际路径和新版本。 | 补丁工具解析出的创建、更新走此接口，后续删除、移动也由文件后端实现。 |
| `commands.run(spec, cancel) → CommandResult` | 启动一次前台 PowerShell。记录调用归属，返回退出状态、退出码、标准输出、标准错误。宿主可按本次调用中断。 | 以后可增加后台作业与查询，或替换进程启动方式。 |
| `policy.check(context, operation) → allow / deny / ask` | 文件与命令在产生副作用前经过同一判断。默认策略允许已注册操作，业务可注入按 Agent 的策略。 | 增加角色配置、路径范围、命令规则或特定系统管理动作。 |
| `approval.decide(request, cancel) → approve_once / reject / cancelled / unavailable` | 只在 `ask` 时调用。支持宿主回调和无交互的测试实现。缺少答复渠道时返回 `APPROVAL_UNAVAILABLE`。 | 桌面确认框或后续宿主持久审批都可消费同一种请求。 |

例如，宿主先用 `files.read("报价.md")` 取得正文和版本 `v`，再用 `files.write("报价.md", data, Match(v))` 提交修改。若其他调用已改动文件，返回 `STALE_VERSION`，调用方可以重读。若 Windows 拒绝访问或目标被独占，分别返回操作系统拒绝或文件占用的原因，调用方能据此判断重读是否有用。

### Windows 文件与命令

相对文件路径和命令的默认 `cwd` 都相对会话工作目录解析。首版允许宿主当前账户能访问的普通本机路径。文件后端统一解析出实际目标，供权限检查、审批展示和写入共用。工作目录只决定相对路径的起点。

对同一文件，建议由共享文件后端按规范化目标路径排队。调用方需要防止覆盖旧内容时，把读取结果里的 `version` 原样交回。后端拿到锁后重新检查磁盘版本，再通过同目录临时文件替换目标。「仅新建」要使用遇同名文件即失败的发布方式。锁表只负责排队，版本由文件后端根据文件标识、长度和最后修改时间等元数据生成。不同 Worker 若在不同进程，只有把写请求交给同一宿主后端才能共享这张锁表。本机编辑器和自行写盘的脚本也不会经过它。移动和多文件补丁可在后续接入时单独定义部分成功的结果。[DSH 版本与写入实现](../../Penetration_agent/deepseek_harness/packages/fs/fs-local/src/fsio.ts) · [旧项目补丁解析器](../../Penetration_agent/project/skills/common/tools/apply_patch/tool.py)

命令执行器默认使用 **PowerShell 7**（`pwsh.exe`）。宿主显式配置兼容后端时，才使用 **Windows PowerShell 5.1**（`powershell.exe`）。所选后端不可用时，向宿主报告该命令能力不可用。

工具将原始脚本文本交给 Harness。Harness 按所选后端统一处理脚本传递、字符编码和进程参数转义，并将标准输出与标准错误解码为文本。审批展示和执行使用同一份原始脚本。每次调用在绑定的工作目录和环境中启动独立进程，首版无需持久终端。

结构化结果区分「启动失败」「进程已退出」「超时」「取消」和「退出状态待确认」。限制模型一次收到的输出量，标明是否截断，保留的后续内容用 `commands.read_output(call_id, cursor)` 续读。命令期限、输出预算等可调数值放入[现有运行配置](../src/agent_org/harness/configuration.py)。

中断只作用于该会话拥有的调用。已发出停止请求、PowerShell 主进程已退出、整组子进程已退出是三个不同事实。仅在执行器确认后报告相应结果；结果不确定时保留调用标识，不自动重跑。若以后要求统一回收一组子进程，可在 Windows 执行器内部接入 Job Object。[Worker 的中断入口](../src/agent_org/harness/agent_loop/loop.py) · [Windows Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)

### Read Set 与 Write Set

将这两个集合作为**一次操作的资源说明**。Read Set 列出操作会读取或检查的目标，Write Set 列出它可能修改的目标。由可信工具或文件后端根据已解析的参数生成，供策略判断、审批展示和事件记录使用。每个集合都能表达「已知目标」或「未知」，空集合表示已知没有该类访问。

| 操作示例 | Read Set | Write Set |
| --- | --- | --- |
| 读取 `报价.md` | `{报价.md}` | `∅` |
| 按读取时的版本更新 `报价.md` | `{报价.md}`，检查旧版本 | `{报价.md}` |
| 仅在不存在时创建 `纪要.md` | `{纪要.md}`，检查是否存在 | `{纪要.md}` |
| 运行任意 PowerShell 脚本 | 未知 | 未知 |

操作涉及的路径与 Agent 获准访问的路径分别保存。例如，一个 Agent 可以被允许读取整个项目，而一次读取请求只涉及 `报价.md`。Shell 的副作用可能来自脚本、子进程或执行时才确定的路径；它的 `cwd`、模型填写的用途或命令名称都不足以推导完整集合。首版直接保留「未知」，按命令权限作决定。

## 命令审批和系统管理权限

以宿主为两个 Agent 绑定不同的策略为例。执行 Worker 调用 `Get-ChildItem -Name` 可以直接运行，复核 Worker 调用同一命令可以要求审批。审批只在业务选用相应策略时触发。

1. 沙箱先生成不可变的操作记录，含请求标识、事项和 Agent、规范化的目标或完整命令、实际 PowerShell、工作目录、环境配置标识、用途及资源集合。审批界面从这份记录展示用户将放行的动作。
2. `allow` 进入执行器，`deny` 返回 `PERMISSION_DENIED`。遇到 `ask`，宿主通过 `ApprovalPort` 取得决定。等待期间不持文件锁或执行器的公共锁，其他事项可以继续。拒绝、取消、超时或审批渠道不可用时都不启动命令。
3. `approve_once` 仅消费本次请求一次。执行前复核会话仍有效、操作和授权仍匹配。修改脚本、工作目录或目标会产生新请求。命令已启动而回执丢失时记录状态待确认。审批结果只决定应用是否发起操作，Windows 仍按当前令牌检查访问权限。

首版只需可注入的审批回调。需要跨重启等人答复时，再由宿主保存请求、决定和执行状态，按事项恢复。普通会话恢复日志本身不足以证明一条有副作用的命令尚未执行。[总体架构中的宿主确认与恢复](AgentOrg_总体架构建议.md)

| 能力 | 首版提供 | 后续扩展 |
| --- | --- | --- |
| 文件与命令 | `fs.read`、`fs.write`、`command.run`，宿主可取消所属命令 | 限定目录、只读文件工具、受限命令执行器 |
| 系统进程与服务 | 预留独立的操作标识、资源目标与策略入口 | 例如 `system.service.query` 与 `system.service.change` 分别授权，目标为具体服务名 |
| 注册表、软件安装、网络 | 预留按资源类型扩展操作的接口 | 例如 `system.registry.read` 与 `system.registry.write` 分别绑定注册表处理器，安装软件或配置网络另设操作类型 |
| 管理员权限 | 首版使用宿主当前令牌 | 需要提升权限时，另接支持该能力的执行后端和显式审批 |

扩展一种系统能力时，由宿主注册操作类型、参数契约和可信处理器。例如将 `system.service.query` 绑定到接收服务名的查询函数，仍由 `policy.check` 在调用前判定权限。未注册处理器的操作返回 `UNSUPPORTED_CAPABILITY`。如果要对某个角色承诺「不能修改注册表」等系统级约束，还要限制该角色可用的通用 Shell，或换成能真正执行该约束的后端。单独禁用一个注册表工具仍会留下 PowerShell 自身的系统访问能力。

## 实施顺序与验收

1. **先打通本机路径。** 实现会话绑定、文件读写、前台 PowerShell、直接放行策略。用临时目录验证中文及带空格路径、仅新建、带版本替换、旧版本拒绝、系统拒绝访问和文件占用。版本冲突时原文件应保留。
   命令验收分别覆盖默认 PowerShell 7、显式配置的 Windows PowerShell 5.1 和所选后端缺失。对两个可用后端传入同一份包含中文、引号、带空格路径和换行的脚本，核对脚本语义及两路输出的文本。
2. **接入权限与审批。** 用两个模拟 Agent 和可计数的假执行器验证允许、拒绝、需要审批、取消和渠道不可用。只有被放行的原请求能使启动次数增加一次。报价 Worker 等审批时，纪要 Worker 仍能完成自己的操作。分别检查已知空集合与未知文件影响。
3. **接入工具与生命周期。** 在隔离工作区验证退出码、双输出流、输出续读、超时与取消、跨会话访问命令结果被拒。核对 Worker 与入站 MCP 实际列出的工具，验证未绑定本机能力的 MCP 连接不会发布这些工具。工具和参数用法写在各自的 description 中。
4. **有业务需求再扩展。** 后台命令、跨重启审批、系统管理工具和操作系统级隔离分别接入。若改变模型调用方式，按固定模型、任务和权限配置评估参数合法率、纠错次数、完成情况和耗时；本设计没有进行模型效果测试。[工具使用说明](工具使用说明.md) · [项目验收场景](AgentOrg_基础用户需求.md)
