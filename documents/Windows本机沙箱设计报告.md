# Agent-org Windows 本机沙箱设计报告

现行管理 API、Windows 执行条件、配置和回归入口见[沙箱接入与验收](Windows沙箱接入与验收.md)。

**首版用受限令牌、强制完整性控制（MIC）和删除权限保护，约束 PowerShell 对受管工作区的写入、删除与重命名。** 宿主为每个 Agent 选择文件访问模式和命令调用权限。只读与工作区可写模式启用三层保护，显式授权的完全访问模式使用宿主原令牌。

这里的「本机」指运行执行服务的 Windows 机器。宿主用同一份会话授权配置文件工具和命令执行器。`powershell` 开关决定能否启动命令，文件访问模式决定启动时使用哪个令牌。[Windows 访问令牌](https://learn.microsoft.com/en-us/windows/win32/secauthz/access-tokens)

| 会话文件访问模式 | 文件工具 | PowerShell 获准启动时的执行方式 |
| --- | --- | --- |
| 只读 | 允许读取，拒绝创建、覆盖、删除和重命名 | 使用 Low 完整性的写受限令牌，限制 SID 列表不含工作区能力 SID。之前留下的工作区授权和 Low 标签可以保留。 |
| 工作区可写 | 允许在授权工作区内创建、覆盖、删除和重命名 | 使用 Low 完整性的写受限令牌，加入当前工作区的能力 SID。宿主核对授权目录的访问控制项和 Low 标签。 |
| 完全访问（宿主显式授权） | 在当前 Windows 账户权限内读写 | 普通本机执行器使用宿主原令牌，遵守磁盘上现有的 ACL 和完整性策略，权限上限为宿主账户现有权限。 |

**复核 Agent 的例子。** 配置为 `read=允许、write=禁止、powershell=允许` 时，宿主将会话绑定到只读模式。调用 `files.write` 会被拒绝；调用 PowerShell 则可以读取材料，但用 `Set-Content` 修改同一受管文件时，Windows 会拒绝写入。Harness 无需推断脚本的读写行为。如果当前后端无法建立所需令牌、设置完整性级别或核对有效的目录安全描述符，该会话的命令调用返回失败，禁止用宿主原令牌重试。

## 两个已有项目中值得沿用的做法

| 查看的实际路径 | 已有实现 | 对 Windows 初版的取舍 |
| --- | --- | --- |
| 旧项目 WSL 的环境绑定 | 宿主通过 `EnvironmentController.prepare` 选择插件并保存本次运行的 `EnvironmentSpec`。恢复时按原绑定找到后端，WSL 插件向实际运行环境查询状态并核对策略。旧项目的 `windows-native` 插件在 `probe()` 中明确返回不可用。[环境控制器](../../Penetration_agent/project/src/penetration_agent/harness/environments/controller.py) · [WSL 插件](../../Penetration_agent/project/src/penetration_agent/harness/environments/plugins/wsl.py) · [Windows 占位实现](../../Penetration_agent/project/src/penetration_agent/harness/environments/plugins/native.py) | 沿用宿主选后端、按会话绑定、恢复时核对能力的做法。为本项目写一个本机后端，不把旧插件改名当作实现。 |
| 旧项目 WSL 的文件视图和发布 | 准备运行时，宿主按 Agent 视图筛选项目快照。WSL 内的 `viewfs` 在工作区的打开、读、写和重命名等操作上检查权限。可写工作区发布检查点时会核对宿主文件基线，遇到用户已改动的文件会报冲突。另有 `capture_and_lock(submission_id, paths)` 用于固定送审材料。[快照准备](../../Penetration_agent/project/src/penetration_agent/harness/sandbox/runner.py) · [文件访问检查](../../Penetration_agent/project/src/penetration_agent/harness/sandbox/native/viewfs.c) · [版本发布与送审锁](../../Penetration_agent/project/src/penetration_agent/harness/workspace/workspace_versions.py) | Windows 首版直接读写本地文件。保留文件服务、基线检查的接口。用本机文件工具时无需复制项目、同步两套视图或长时间锁住送审材料。 |
| 旧项目 WSL 的命令生命周期 | `RuntimeServices` 绑定本次运行的作业服务。`ExecutionClient` 持有宿主分配的 owner，读取和停止作业都受归属约束。关闭时先请求取消，再查询作业是否实际结束。传输失败可能意味着命令已经执行。[运行时服务](../../Penetration_agent/project/src/penetration_agent/harness/tools/runtime_services.py) · [命令客户端](../../Penetration_agent/project/src/penetration_agent/harness/environments/plugins/wsl_client.py) · [作业归属检查](../../Penetration_agent/project/src/penetration_agent/harness/sandbox/native/execution_service.py) | 保留命令归属、取消和结果不确定的语义。执行器换成本机 PowerShell，省去跨 WSL 的 RPC 和常驻作业服务。 |
| DSH 的文件、命令与审批 | 文件工具通过文件系统接口提交修改，本地文件系统按目标路径排队并可校验预期版本。PowerShell 有独立的本机执行器，工具层在需要扩大授权时调用审批服务，受限执行器再接平台隔离后端。[文件接口](../../Penetration_agent/deepseek_harness/packages/fs/fs/src/index.ts) · [本地写入](../../Penetration_agent/deepseek_harness/packages/fs/fs-local/src/index.ts) · [本机 PowerShell](../../Penetration_agent/deepseek_harness/packages/shell/pwsh-local/src/index.ts) · [命令审批入口](../../Penetration_agent/deepseek_harness/packages/shell/tool-pwsh/src/index.ts) | 文件和命令分别实现，共用一次调用的权限判断。Windows 执行器依据会话模式选择令牌。以后更换环境时保留工具的名称、参数和结果。 |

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
      → 文件后端按会话文件权限读写 / 命令执行器用会话指定的 Windows 令牌启动 PowerShell
```

**宿主决定，沙箱执行绑定。** 宿主提供项目、事项、Agent、工作目录、选定的后端和权限模式。沙箱核对选择、建立运行环境并返回会话标识。工具适配器在实际分发时提供本次调用标识，沙箱在对应会话中执行。模型只填路径、文本、命令等业务参数。`purpose` 可用于解释调用意图，权限判断以宿主身份和实际操作为准。

建议把沙箱契约、本机后端放在 `src/agent_org/sandbox/`，文件工具和命令工具及其插件清单放在根目录 `tools/`。宿主只在绑定了沙箱的会话中，用现有 `ToolAdapter.register_plugin()` 注册这些工具，并通过 `add_cleanup(..., interrupt=...)` 接入中断。当前适配器的 `runtime_services` 和 `sandbox_broker` 还会改变 common 插件和可选 Skill 的加载范围，因此建议显式绑定新工具，避免给这两个旧参数赋值时顺带改变已有会话。[工具适配器](../src/agent_org/harness/tools/adapter.py) · [现有工具清单](../tools/common/plugin.json)

Worker 继续走内部调用。入站 MCP 如需发布本机命令，由宿主给该连接单独绑定身份、工作区和工具选择，调用同一个沙箱入口。出站第三方 MCP 服务在对方环境里执行，本机文件策略无法约束它的读写。[入站 MCP 实现](../src/agent_org/harness/mcp/server.py) · [MCP 客户端接入方案](MCP客户端接入方案.md)

已有读文件的工具也要沿实际入口接入。例如 `view_image` 先校验截图，模型发送图片和 MCP 返回图片时还会读取内容。接入文件服务时应覆盖这些读取点，并沿用当前运行的截图目录和图片限制。[截图工具](../tools/common/view_image.py) · [模型截图输入](../src/agent_org/harness/model/screenshot_inputs.py)

## 首版接口

### 后端、权限模式与会话

沙箱向宿主及其他可信组件提供以下五个管理 API。后端（`backend_id`）标识实际执行程序的实现，例如 Windows 本机后端。`PermissionProfile` 表示该后端支持的资源权限模式；同一 Windows 后端可提供只读、工作区可写和完全访问三种模式。PowerShell 7 和 5.1 是命令执行器的版本选择。首版接口可以用进程内 Python 对象实现。

| API | 沙箱负责回答或执行的内容 |
| --- | --- |
| `list_backends()` | 列出已注册的后端。每项返回 `backend_id`、供用户选择时展示的 `name` 和 `description`，以及当前机器上的可用状态和不可用原因。 |
| `list_profiles(backend_id)` | 列出该后端声明支持的 `profile_id`、名称、资源范围、限制，以及当前探测状态（可选、不可用或待绑定确认）和原因。例如，受限命令需要能创建受限进程，工作区可写还需要核对目标目录的 DACL 和强制完整性标签。与具体工作区有关的条件在绑定时验证。 |
| `open_session(binding)` | 宿主提交 Agent 身份、所选 `backend_id`、`profile_id`、工作区和获准的操作。沙箱检查后端与模式是否匹配，在该工作区验证并建立要求的执行边界，成功后返回带 `session_id` 的 `SandboxSession`。无法落实所请求的权限时返回原因，不发布可运行的会话。 |
| `describe_session(session_id)` | 返回该会话实际绑定的 Agent、后端、权限模式、有效资源范围，以及各操作的允许、拒绝、需审批或不可用状态。同时返回后端能强制执行的限制、覆盖范围及供模型使用的简短描述。宿主用派工时保存的会话标识查询指定 Agent 的当前环境。 |
| `close_session(session_id)` | 停止接收新调用，取消并回收该会话所属作业，释放令牌、句柄和会话专属授权，清空该会话的文件观测。返回已关闭或仍待清理的状态；重复关闭不影响其他会话及其共享的工作区授权。 |

**沙箱选择器。** 名称和简介由各后端在注册时提供。`name` 用作选项标题，`description` 用一句话说明提供什么执行环境。即使后端暂不可用，选择器也展示同一名称和简介，并单独显示不可用原因。用户选中后，宿主用稳定的 `backend_id` 查询权限模式。

示例选项：**Windows 本机沙箱** — 在运行服务的 Windows 机器上处理文件和运行 PowerShell 命令。

**运行时事实由沙箱生成。** `describe_session` 根据成功绑定的模式、宿主授予的操作和实际可用的执行器计算结果。例如，后端支持 PowerShell，但宿主对该 Agent 关闭了命令权限，会话描述就应显示命令已禁用。需审批的操作应显示为「需审批」，完全访问应说明权限上限是宿主账户。能力描述表达策略允许尝试的范围，单次文件操作仍可能因 Windows 权限或文件占用而失败。

**模型描述与执行共用同一份生效权限。** 沙箱生成仅含模型可见事实的描述，Harness 在组装本轮上下文时使用，并与本轮实际发布的工具核对。例如，复核 Agent 的描述可以是「受管工作区可读、禁止写入；PowerShell 已启用，写入该工作区受到同样限制」。工具用法和参数仍由工具 Schema 说明。每次执行都按会话检查实际操作和目标；受管文件由文件后端检查，Windows 通过受限令牌、MIC 和目录删除权限检查约束受限 PowerShell。会话信息不向模型暴露原始令牌、私有宿主路径或其他 Agent 的状态。

### 会话操作与审批

| 接口 | 首版行为 | 替换或扩展的位置 |
| --- | --- | --- |
| `files.read(path) → FileRead` | 文件后端返回内容、目标标识和版本。Harness 根据实际交给模型的内容登记观测。 | 将来替换存储、限定可读目录或增加按范围读取。 |
| `files.write(path, data, condition) → FileChange` | Harness 提供仅新建或匹配旧版本的条件。文件后端核对后写入，返回已确认的新版本。 | 补丁工具解析出的创建、更新走此接口，后续删除、移动也由文件后端实现。 |
| `commands.run(spec, cancel) → CommandResult` | 创建命令作业，有限等待结束、明确交互、新无输出事件或前台期限，返回当前结果和作业引用。 | 同一作业可继续读取、输入、等待或取消，见下文的 ProcessRuntime 接口。 |
| `policy.check(context, operation) → allow / deny / ask` | 文件与命令在产生副作用前经过同一判断。按会话授权决定是否调用；单次放行只在绑定的文件访问模式内生效。 | 增加角色配置、路径范围、命令规则或特定系统管理动作。 |
| `approval.decide(request, cancel) → approve_once / reject / cancelled / unavailable` | 只在 `ask` 时调用。支持宿主回调和无交互的测试实现。缺少答复渠道时返回 `APPROVAL_UNAVAILABLE`。 | 桌面确认框或后续宿主持久审批都可消费同一种请求。 |

例如，Agent 完整读取 `报价.md` 后，只需向工具提交路径和新内容。Harness 自动取出该会话的观测版本 `v`，向后端提交 `files.write(path, data, Match(v))`。如果目标已改动，返回 `STALE_VERSION` 并要求重读。版本和写入条件属于内部接口。

### Windows 文件与命令

相对文件路径和命令的默认 `cwd` 都相对会话工作目录解析。文件后端按会话权限检查目标；完全访问模式下仍受宿主账户权限约束。文件后端统一解析出实际目标，供权限检查、审批展示和写入共用。工作目录只决定相对路径的起点。

对同一文件，建议由共享文件后端按规范化目标路径排队。Harness 将该次修改的预期条件随请求交给后端。后端拿到锁后重新检查磁盘版本，再通过同目录临时文件替换目标。「仅新建」要使用遇同名文件即失败的发布方式。锁表只负责排队，版本由文件后端根据文件标识、长度和最后修改时间等元数据生成。不同 Worker 若在不同进程，只有把写请求交给同一宿主后端才能共享这张锁表。本机编辑器和自行写盘的脚本也不会经过它。移动和多文件补丁可在后续接入时单独定义部分成功的结果。[DSH 版本与写入实现](../../Penetration_agent/deepseek_harness/packages/fs/fs-local/src/fsio.ts) · [旧项目补丁解析器](../../Penetration_agent/project/skills/common/tools/apply_patch/tool.py)

对实际目标、硬链接和重解析点的处理，以及原子替换前后 DACL、MIC 与所有者的核对，按[安全发布要求](AgentOrg_沙箱权限边界补充设计报告.md#3-原子替换不得扩大文件权限)执行。

命令执行器默认使用 **PowerShell 7**（`pwsh.exe`）。宿主显式配置兼容后端时，才使用 **Windows PowerShell 5.1**（`powershell.exe`）。所选后端不可用时，向宿主报告该命令能力不可用。

工具将原始脚本文本交给 Harness。Harness 按所选后端统一处理脚本传递、字符编码和进程参数转义，并将标准输出与标准错误解码为文本。审批展示和执行使用同一份原始脚本。每次调用在绑定的工作目录和环境中启动独立进程，首版无需持久终端。

结构化结果区分启动失败、运行中、已退出、超时、取消和退出状态待确认。一次启动产生一个内部 `job_id`，后续输出用 `commands.read_output(job_id, cursor)` 续读。最初工具调用及每次后续调用各有自己的 `call_id`。

中断只作用于当前会话所属的作业。首版由 Windows Job Object 管理每个作业的进程组，分别记录停止请求、主进程退出及进程组退出确认。[Worker 中断入口](../src/agent_org/harness/agent_loop/loop.py) · [Windows Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)

### 受管工作区的三层文件保护

1. **受限令牌与能力 SID。** Harness 用 `CreateRestrictedToken` 派生写受限令牌，通过 `CreateProcessAsUserW` 启动指定 PowerShell。宿主在授权工作区的 DACL 中给该工作区的能力 SID 设置可继承的修改权限，包含目标对象自身的 `DELETE`。不同工作区使用不同能力 SID。只读令牌省略写入能力 SID。[DSH 令牌构造](../../Penetration_agent/deepseek_harness/packages/sandbox/sandbox-windows-acl/src/token.ts)
2. **强制完整性控制。** 两种受限进程的令牌都降到 Low。获准写入的目录在 SACL（系统访问控制列表）中设置可继承的 Low 强制标签，采用 `SYSTEM_MANDATORY_LABEL_NO_WRITE_UP` 策略。Windows 先做完整性检查，阻止 Low 进程写入通常为 Medium 的对象。工作区标为 Low 后，写操作仍须通过 DACL 和限制 SID 检查。[Microsoft MIC 说明](https://learn.microsoft.com/en-us/windows/win32/secauthz/mandatory-integrity-control)
3. **删除与重命名保护。** Windows 可依据目标自身的 `DELETE` 或父目录的 `FILE_DELETE_CHILD` 授权删除或重命名。宿主在授权根目录的 DACL 上为 Everyone 添加拒绝 `FILE_DELETE_CHILD` 的 ACE（访问控制项），设置 `CONTAINER_INHERIT_ACE`，使它仅向子目录继承。文件保留自身的删除权限检查。这样工作区可写令牌可以凭目标上的授权正常删除，只读令牌和其他工作区的令牌都不能借用父目录的这项权限。[DSH 目录授权实现](../../Penetration_agent/deepseek_harness/packages/sandbox/sandbox-windows-acl/src/acl.ts) · [Microsoft 删除权限说明](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-deletefilew)

宿主只在自己管理的专用工作目录设置这些授权，核对既有文件及子目录的有效继承状态。目录上的拒绝项也影响宿主自身通过父目录删除子项的权限，常驻 Low 标签会改变其他 Low 进程对该目录的完整性检查结果。降级时先停发旧会话调用，确认原可写进程及其所属子进程均已退出，再发布只读绑定。任何一层准备或核对失败，都向宿主报告，禁止回退到原令牌。

授权的原有状态、共享者和本次变更在修改磁盘前登记。初始化中断后，宿主核对实际权限再补偿，保护其他会话的有效授权。权限变更须先确认用户已主动暂停该 Agent，再清理并重新绑定。[权限边界补充设计](AgentOrg_沙箱权限边界补充设计报告.md)

### 既有受限令牌原型的验证范围

独立原型在 Windows build 26100 上用 PowerShell 7.6.9 和 Windows PowerShell 5.1 验证了令牌与 DACL 下的读取、新建、覆盖以及子进程写入。下表记录该次实测。加入 MIC 和父目录删除拒绝项后的行为列入首版待验收场景。

| 实际进程权限 | 读取工作区及相邻目录 | 工作区新建 / 覆盖 | 相邻目录新建 / 覆盖 | 脚本再启动同版本 PowerShell 新建文件 |
| --- | --- | --- | --- | --- |
| 宿主原令牌 | 两处成功 | 成功 | 成功 | 两处成功 |
| 写受限令牌，无工作区 SID | 两处成功 | 拒绝 | 拒绝 | 两处拒绝 |
| 写受限令牌，含工作区 SID | 两处成功 | 成功 | 拒绝 | 仅工作区成功 |

**实验条件。** 每次实验新建两个同级临时目录，分别设置受保护的 DACL。两边都授予宿主用户完全控制，仅在工作区额外授予随机生成的工作区 SID 可继承的「修改」权限，再创建测试文件。两种受限令牌都从宿主主令牌派生，使用 `CreateRestrictedToken(DISABLE_MAX_PRIVILEGE | WRITE_RESTRICTED)`，限制 SID 列表都包含登录 SID 和 Everyone，工作区可写模式才加入工作区 SID。探针使用 `CreateProcessAsUserW` 指定令牌启动脚本。Windows 同时检查原有身份和限制 SID；在这个配置中，限制 SID 的附加检查只针对写访问。[CreateRestrictedToken](https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-createrestrictedtoken) · [Restricted Tokens](https://learn.microsoft.com/en-us/windows/win32/secauthz/restricted-tokens)

每个后端的三组都执行同一份脚本，以 `Get-Content` 读回宿主预置的内容，以 `Set-Content` 尝试覆盖和新建。只有收到 Windows 拒绝访问（`0x80070005`）才计为权限拒绝。宿主另外核对退出码、原文件内容和新文件是否存在。第一次尝试带 `CREATE_NO_WINDOW` 的启动配置时，受限进程在执行脚本前以 `0xC0000142` 退出；另一版探针中的 .NET 方法又受到 PowerShell 语言模式限制。表中只计入成功启动并完成文件测试的运行。通过的配置沿用宿主控制台、隐藏窗口，在子令牌默认 DACL 中添加登录 SID 的 ACE；未更改用户桌面或真实项目的 ACL。

**受限启动。** Harness 通过 `CreateRestrictedToken` 派生会话所需的主令牌，再将该令牌交给 `CreateProcessAsUserW`。对于从调用方自身主令牌派生的受限令牌，Windows 对 `SeAssignPrimaryTokenPrivilege` 有特例；实际部署仍需探测进程启动是否成功。[CreateProcessAsUserW](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-createprocessasuserw)

**可承诺的范围。** 本次证明的是两个指定 DACL 的普通文件目录。写受限令牌保留原有读权限；如果还要求隐藏工作区外的内容，需要另外设计读取隔离。登录 SID 或 Everyone 已获得写权限的其他对象也可能通过附加检查，生产版不能据这张表承诺整台机器只读。建议先面向宿主创建、ACL 可核对的专用工作目录开放受限模式。接入时还需核对已有文件是否继承授权、进程可继承的句柄和桌面边界。Harness 内以宿主身份执行的 `files.write` 也必须执行相同的会话策略，PowerShell 的令牌只约束使用该令牌的进程。DSH 同样将其 Windows 实现标为部分约束。[DSH 令牌实现](../../Penetration_agent/deepseek_harness/packages/sandbox/sandbox-windows-acl/src/token.ts) · [DSH 文件访问测试](../../Penetration_agent/deepseek_harness/packages/shell/pwsh-sandbox/tests/acl.e2e.ts)

### FileLockRegistry（单文件互斥锁表）

共享文件后端按 `target_key → {mutex, refs}` 保存锁条目。同一路径的各会话共用该条目。`refs` 统计已登记且尚未清理完毕的请求，涵盖准备获取锁、正在等待、正在持锁及刚解锁待清理的阶段。最后一个请求退出后立即回收条目，使锁表大小随当前活动的目标数变化。会话暂停、销毁或观测记录被 LRU 淘汰，都不影响其他请求正在使用的文件锁。

| 阶段 | 锁表操作 |
| --- | --- |
| 准备获取锁 | 在登记表互斥锁内按键查找或创建条目，并将 `refs` 加一，再把该条目交给本次请求。 |
| 排队和执行 | 释放登记表互斥锁后，才等待目标的 `mutex`。拿到文件锁后执行版本核对和文件操作。其他路径可以同时登记和执行。 |
| 等待取消、超时或获取失败 | 确认底层等待已经撤销或退出，再归还引用。若取消与获取同时发生且请求实际拿到了锁，走持锁清理路径。仅收到取消信号时，继续保留仍在等待或执行的请求引用。 |
| 完成或异常退出 | 每个请求通过同一个清理出口归还引用一次。持锁请求先结束文件操作并释放 `mutex`，再在登记表互斥锁内将 `refs` 减一；若归零且表项仍为本次登记的条目，当场删除。 |

查找与加一、减一与按键删除分别是受同一把登记表锁保护的临界区。例如 A 解锁时已有 B 等待，B 的引用会让原条目继续存在，后来到达的 C 仍使用同一把文件锁。只有旧条目已无任何使用者时，C 才可能为该键创建新锁。磁盘 I/O 和文件锁等待均在登记表临界区外进行。

### FileObservationStore（文件观测状态管理）

Harness 的文件操作策略层按会话保存 Agent 实际掌握的单文件状态。Windows 文件后端负责生成稳定的 `target_key` 和不透明版本，在同一目标的锁内核对条件并写入。切换文件后端可以复用观测策略，模型端的工具 Schema 只包含业务参数。DSH 也按会话和目标保存观测，由策略生成写入条件。[DSH 文件观测策略](../../Penetration_agent/deepseek_harness/packages/fs/fs-observation-policy/src/index.ts)

**记录与更新。** 在当前工作区和后端绑定下，以 `(session_id, target_key)` 查找记录。记录包含 `present(version)` 或 `absent`，并维护最近使用时间或等价的 LRU 顺序。不同会话独立记录同一个文件。

| 事件 | 对发起会话的处理 |
| --- | --- |
| 完整文件内容已交给模型 | 记录与该份内容对应的版本。局部读取或截断结果不建立、也不刷新整文件基准。 |
| 后端明确确认目标不存在，并已告知 Agent | 记录 `absent`。权限拒绝与一般读取失败均不能证明文件不存在。 |
| 成功新建、编辑或覆盖 | 用后端确认的本次提交版本更新记录。成功删除则记录 `absent`。 |
| 版本冲突 | 保留旧观测，要求重读。禁止用一次磁盘状态查询把旧基准替换为最新版本。 |
| 是否已写入无法确认 | 使该目标的观测失效，后续按未观测处理。其他会话的修改不更新本会话的记录。 |

**写入决策。** 宿主先检查权限，再根据观测生成内部条件。完全访问模式也适用这套 Agent 工具的版本规则。

| 此会话对目标的观测 | `write` | `edit` |
| --- | --- | --- |
| `present(v)` | 仅允许 `Match(v)` 覆盖 | 仅允许基于 `v` 修改 |
| `absent` | 仅允许原子 `CreateIfAbsent` | 返回文件不存在 |
| 无记录（含回收或失效） | 仅允许原子 `CreateIfAbsent` | 要求先完整读取 |

在同一模型工具批次分发前，策略层为每个修改请求固定条件。即使同批并行读取或写入随后更新了会话记录，已发出的请求仍携带原条件。后端在目标锁内比较磁盘当前版本，匹配才发布修改。建新文件时若目标已出现，返回冲突并保留对方文件。[工具批次分发](../src/agent_org/harness/tools/adapter.py)

**接口与生命周期。** 策略层通过 `get(session_id, target_key)` 取观测快照，通过 `record(session_id, target_key, observation)` 登记已确认的结果；`invalidate(session_id, target_key)` 删除单条记录，`clear_session(session_id)` 释放整份会话状态。表内查询、更新和淘汰需支持并发调用，磁盘互斥锁由共享文件后端持有。会话暂停或等待时保留记录，同一 Harness 进程恢复执行时继续使用。会话销毁或工作区、后端重新绑定时清理，并防止旧绑定的在途结果写回新表。Harness 重启后从空表开始。

**容量配置。** 每个会话独立按 LRU 淘汰，容量由[项目统一运行配置](../src/agent_org/harness/configuration.py)中的 `FILE_OBSERVATION_MAX_ENTRIES_PER_SESSION` 指定，单位为条。宿主构造观测表时传入配置值，观测表构造函数、工具和后端均无需再写默认数值。首版采用内存存储，不设 TTL 定时器。容量、完整读取和非持久化是 Agent-org 的首版取舍。

该表只为受管文件工具提供单文件条件写入，不监听文件变化，也不维护跨文件事务依赖。PowerShell、编辑器等外部写入仍受前述文件后端的并发边界约束：它们不会取得该后端的锁。

### Read Set 与 Write Set

将这两个集合作为**一次操作的资源说明**。Read Set 列出操作会读取或检查的目标，Write Set 列出它可能修改的目标。由可信工具或文件后端根据已解析的参数生成，供策略判断、审批展示和事件记录使用。每个集合都能表达「已知目标」或「未知」，空集合表示已知没有该类访问。

| 操作示例 | Read Set | Write Set |
| --- | --- | --- |
| 读取 `报价.md` | `{报价.md}` | `∅` |
| 按读取时的版本更新 `报价.md` | `{报价.md}`，检查旧版本 | `{报价.md}` |
| 仅在不存在时创建 `纪要.md` | `{纪要.md}`，检查是否存在 | `{纪要.md}` |
| 运行任意 PowerShell 脚本 | 未知 | 未知 |

操作涉及的路径与 Agent 获准访问的路径分别保存。例如，一个 Agent 可以被允许读取整个项目，而一次读取请求只涉及 `报价.md`。Shell 的副作用可能来自脚本、子进程或执行时才确定的路径；它的 `cwd`、模型填写的用途或命令名称都不足以推导完整集合。首版保留「未知」。命令获准启动后，由 Windows 按会话令牌、对象完整性标签及有效 DACL 执行访问检查。

## ProcessRuntime 与后台命令执行

每次 PowerShell 调用从启动起就是一个有归属的作业。沙箱管理进程、输入输出、交互事实和回收。模型短编号、提醒和 Agent 等待由 Harness 管理，见 [Harness 后台作业调度与交互管理设计](Harness后台作业调度与交互管理设计.md)。

### 前台等待与运行期限

每次启动必须提供 `yield_time_ms` 和 `timeout_ms`（毫秒），可选 `no_change_timeout_seconds`（秒）。完成、明确待答请求或新发生且仍有效的无输出事件均可提前结束前台等待，返回作业状态和已收集的输出范围。前台等待到期时，原进程保留令牌、绑定代次、工作目录和通信通道继续运行。命令从实际启动起计算硬期限，审批等待不计入，等待输入或暂停 Agent 也不延长硬期限。单次 `wait_job` 的等待期限由 Harness 管理。[四类时间参数](AgentOrg_后台命令执行与交互调度设计.md#四类时间参数)

![未启用无输出软超时时的前台返回分支](assets/command-jobs/foreground.png)

启用软超时时，`JOB_NO_OUTPUT` 另可提前结束本次前台等待，返回 `wake_reason=no_change_timeout`。

### ProcessMonitor 的无输出软超时

stdout 或 stderr 收到非空新增字节即开始新的静默区间，相同文本再次输出也会刷新计时。监控在收集器接收输出时更新，独立于缓存淘汰和模型是否读取。查询状态、读取缓存、提交输入、用户提醒和执行器心跳都不算新增进程输出。如果接入 ConPTY，按实际终端输出计数；改用屏幕快照的后端应单独描述其观测语义。

1. 实际启动时建立首个静默区间，`last_output_at` 初始为空。启用软超时时，按本作业阈值安排异步定时器。作业有新输出时更新最近输出时间、增加 `output_generation` 并重设到期点。
2. 回调在同一作业的同步边界内复核绑定、运行状态、当前单调时间、输出代次和已通知代次。仍在运行且当前区间首次到期才发出 `JOB_NO_OUTPUT`，载荷含阈值、最近输出时间、静默时长、输出代次与当时状态，沿用完整的作业事件身份。
3. 同一静默区间只发一次。即使 Agent 多次等待、查询或输入也不重发。新输出使下一段静默重新有资格触发；关闭功能、进入回收或结束时撤销相关定时器。每个作业独立计时，沙箱无需轮询进程或请求模型。静默状态可与 `RUNNING` 并存，交互状态仅由明确交互事件更新。

### JobRegistry 和作业状态

`job_id` 全局标识一次命令执行，`call_id` 标识一次工具调用。读取、输入、等待、取消可以指向同一作业，同时保留各自的调用编号。即使启动时复用两者的标识值，也分别保留两个字段。内部标识由沙箱与可信组件交换。

| 登记内容 | 字段与用途 |
| --- | --- |
| 身份和绑定 | `job_id`、`session_id`、`agent_id`、启动调用的 `call_id`、`binding_generation`。每次操作和事件均核对所属会话与绑定代次。 |
| 启动与进程组 | `command` 保存原始命令，`cwd` 保存实际目录。`process_handle` 用于查询主进程，`job_handle` 用于管理进程组，`process_group_exited` 记录是否确认整组退出。 |
| 时间与结束事实 | `status`、`started_at`、`deadline`、`finished_at`、`exit_code`、`termination_reason`、`error` 和异步等待使用的 `completion_event`。主进程退出码与进程组状态分别保存。 |
| 输入输出 | `stdout`、`stderr` 分别指向缓冲区或受管日志。`output_truncated` 标记历史输出缺失。`stdin_handle`、`input_lock` 和 `io_mode` 记录输入通道、串行写入和管道或终端类型。 |
| 交互 | `interaction_state`、`interaction_id` 标记当前明确请求及其状态。例如作业为 `RUNNING` 时，交互状态可以同时为 `WAITING_INPUT`。 |
| 最近信号 | `last_output_at`、`last_input_at` 分别记实际新增输出和已确认提交的输入。只有可信后端明确报告进度时才填写 `last_progress_at`。`last_health_check_at` 记录实际检查时间。 |
| 观测状态 | `health_status`（如 `NORMAL`、`NO_OUTPUT`、`UNKNOWN`）、`health_reason` 保存观测事实及其依据。 |
| 每作业静默计时 | `no_change_timeout_seconds` 和单调时间到期点 `no_change_deadline` 在关闭功能时为空。`output_generation` 标记新输出代次，`last_no_change_notified_generation` 记录沙箱已发出事件的代次；模型送达由 Harness 另记。 |
| 顺序与输出位置 | `event_sequence` 供订阅方排序、重放与去重。`output_cursor` 标记稳定位置，可分 stdout、stderr 维护。 |

`ProcessMonitor` 跟踪 `STARTING`、`RUNNING` 和 `STOPPING`。确认结束后记录 `SUCCEEDED`、`FAILED`、`CANCELLED` 或 `TIMED_OUT`。启动失败可以直接进入 `FAILED`。截止时间到达时先发起终止，取消或超时的终态都要等进程组退出得到确认。若已启动但退出事实暂时无法核实，记录 `STATE_UNKNOWN`、发出 `JOB_STATE_UNKNOWN` 并保留诊断信息。前台与后台描述调用方是否仍在等结果，Agent 的等待状态由调度层另行保存。

![作业启动、运行、停止与结束状态](assets/command-jobs/job-states.png)

### Windows 进程组与回收

1. 核对会话身份、权限绑定和作业并发额度，登记作业。按绑定选择受限令牌或显式完全访问的宿主令牌。
2. 创建该作业专属的 Job Object 及通信通道，设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，约束普通子进程留在组内。
3. 挂起创建 PowerShell，成功加入 Job Object、启动输出收集后才恢复执行。任何一步失败均清理已建资源，包括尚未成功入组的挂起进程。向调用方报告启动阶段和已确认的清理状态。
4. 按原截止时间监控进程组。取消、超时、会话关闭或权限降级时处理该组的进程。只有真正纳入 Job Object 的进程才在其管理范围内。

![受限模式下 Job Object 管理 PowerShell 及其子进程](assets/command-jobs/windows-job.png)

`JobConcurrency` 按沙箱总运行数和每会话运行数分别控制准入。额度已满返回 `JOB_LIMIT_REACHED`。转入后台仍占作业名额，确认结束后释放名额。切换到权限更低的绑定前，先阻止旧代次的新调用并确认整组退出。已完成结果仅在没有等待者、在途输入或审计保留需求时，按容量与 TTL 清理。运行中或清理待确认的作业保留必要的记录与资源。Harness 异常退出依靠最后一个 Job Object 句柄关闭时尽可能回收所属进程；首版恢复后使旧作业引用失效，不重放命令。

普通暂停发生在命令已启动、前台等待尚未结束时，沙箱保留原作业继续运行，结束前台等待并返回其实际状态。Harness 将原调用的工具结果排入续聊请求。[暂停后的续聊投递](Harness后台作业调度与交互管理设计.md#暂停后的续聊投递)

### 输入、输出与明确交互

![ProcessRuntime 向进程发送 stdin 并持续收集 stdout 和 stderr](assets/command-jobs/stdio.png)

**OutputBuffer。** 启动时并行排空 stdout 和 stderr，持续解码、区分流并按稳定游标分页。内存达到预算后可写入受管日志，磁盘容量也受限。到达保留上限仍继续读取管道，按策略丢弃历史，并返回最早可读游标、已返回范围、是否截断和下一游标。回收旧页后游标不重新编号。进程退出后继续读到管道结束，再交付尾部输出。无法排空时标明输出不完整。读取已淘汰区间时报告缺失范围。伪终端只提供合流输出时，由后端如实描述。

**InputController。** 首版保持标准输入可用，按请求顺序将输入送入原作业。写入前核对会话、绑定代次、作业状态、输入权限、审批及通道有效性。若指定 `interaction_id`，同时核对它仍是该作业的当前请求。在串行队列中轮到该输入时复核，过期输入直接拒绝。成功仅证明通道收到了输入；回执不确定时记录状态，不自动重发。标准管道用于文本程序，依赖终端语义的程序预留 ConPTY 后端，待兼容性验证后接入。

**InteractionEvent。** 只有后端的结构化通道能产生明确交互请求。事件携带交互编号、类型、提示、可选项，并可关联输出范围。普通 `pwsh.exe`、标准管道和 ConPTY 均不能保证发现程序何时需要输入。普通输出中的 `Y/n`、CPU 变化和静默时长都不触发 `INTERACTION_REQUIRED`。Agent 可以主动读取输出并输入，用户也可主动提醒。沙箱通过 `describe_session` 公布该后端是否支持标准输入和明确交互事件。

首版计划开发并验证自定义 PowerShell Host。可由 `PSHostUserInterface` 的 `ReadLine()`、`PromptForChoice()` 和 `Prompt()` 发出结构化请求并接收答复；选择题可由 Host 将文字答复转换成选项。对 `ReadLineAsSecureString()`、`PromptForCredential()`，交给用户或可信凭证接口。第三方程序直接读 stdin 时，可使用普通输入通道。自定义 Host 与三层权限保护联合运行仍待实机验证。

### 沙箱命令接口与事件契约

| 内部接口 | 契约 |
| --- | --- |
| `commands.run()` | 启动一次，返回前台完成结果、等待期限到达时的运行状态、明确交互或新无输出软超时。 |
| `commands.get_status()`、`commands.read_output()` | 分别查询权威作业状态和指定游标起的输出页。 |
| `commands.write_stdin()` | 对指定作业输入，可绑定一个仍有效的明确交互编号。 |
| `commands.wait()` | 提供异步状态和事件等待。登记等待者与检查快照并发协调。Harness 决定本次等待的期限并传入取消信号，解除等待后保留作业。 |
| `commands.cancel()` | 请求终止目标作业，返回当前已确认的状态。 |
| `commands.list_jobs()`、`commands.subscribe_events()` | 分别列出本会话作业和向可信组件发送授权范围内的作业事件。 |

事件携带内部事件标识、顺序、发生时间、`job_id`、`session_id`、`agent_id`、`binding_generation` 与事件内容。

| 事件 | 交付的事实 |
| --- | --- |
| `JOB_STARTED`、`JOB_OUTPUT_AVAILABLE` | 进程已启动、有可读的新输出。可合并输出通知，输出本身通过游标读取。 |
| `JOB_NO_OUTPUT` | 当前输出代次首次达到静默阈值，携带运行状态。进程继续运行。 |
| `INTERACTION_REQUIRED`、`INPUT_SENT`、`INTERACTION_RESOLVED` | 后端明确提出请求、输入已提交、后端确认请求已解决。三者分别记录。 |
| `JOB_COMPLETED`、`JOB_FAILED` | 作业正常完成或失败，携带退出和输出信息。 |
| `JOB_TIMEOUT_REQUESTED` | 硬运行期限到达，已请求终止，进入 `STOPPING`。 |
| `JOB_TIMED_OUT`、`JOB_CANCELLED`、`JOB_STATE_UNKNOWN` | 分别表示超时后已确认整组退出、取消后已确认退出、执行或退出状态待核实。主进程退出、进程组退出、输出排空和最终结果发布分别记录。 |

各工具独立的选填项缺省策略、时间参数合法范围与上限、作业并发、内存和磁盘输出预算、完成结果的保留容量与 TTL 均从[统一运行配置](../src/agent_org/harness/configuration.py)读取。两个必填启动期限只取本次调用的显式值。首版保持每次命令独立启动，暂缓持久终端、重启后接管旧作业和跨 Agent 共享作业。PowerShell 与文件工具之间沿用本文已有的并发边界。

### 后台命令的沙箱验收

在隔离工作区验证短命令前台完成，长命令在前台期限后只启动一次并从原截止时间超时。并行作业各自产生大量双流输出，验证收集不中断、游标稳定、截断可辨、退出尾部可续读。分别验证普通管道输入、结构化选择答复、过期交互、并发输入及结果未知时的重复发送防护。

分别验证启动后始终静默、stdout/stderr 任一路收到新字节、相同日志重复、没有输出的连续等待，以及静默回调与结束并发。两个作业使用不同阈值，断言事件代次、硬期限和最终状态各自独立。[跨层时序与验收](AgentOrg_后台命令执行与交互调度设计.md#联调验收场景)

分别制造启动失败、等待登记与退出并发、进程组停止待确认、会话销毁及权限降级，核对实际进程、旧绑定回执、剩余句柄和作业名额。普通后端只输出提示文字时不会仅凭文字生成交互事件；声明支持交互事件的后端应能在前台期限前交付明确请求，输入后按后端反馈记录解决状态。调度与模型交付另按 [Harness 验收场景](Harness后台作业调度与交互管理设计.md#验收场景) 核对。

## 命令审批和系统管理权限

以宿主为两个 Agent 绑定不同的策略为例。执行 Worker 调用 `Get-ChildItem -Name` 可以直接运行，复核 Worker 调用同一命令可以要求审批。审批只在业务选用相应策略时触发。

1. 沙箱先生成不可变的操作记录，含请求标识、事项和 Agent、规范化的目标或完整命令、实际 PowerShell、绑定的文件访问模式、工作目录、环境配置标识、用途及资源集合。审批界面从这份记录展示用户将放行的动作。
2. `allow` 进入执行器，`deny` 返回 `PERMISSION_DENIED`。遇到 `ask`，宿主通过 `ApprovalPort` 取得决定。等待期间不持文件锁或执行器的公共锁，其他事项可以继续。拒绝、取消、超时或审批渠道不可用时都不启动命令。
3. `approve_once` 仅消费本次请求一次。执行前复核会话仍有效、操作和授权仍匹配。修改脚本、文件访问模式、工作目录或目标会产生新请求。命令已启动而回执丢失时记录状态待确认。审批结果只决定应用是否发起操作，进程在会话绑定的令牌下运行。

首版只需可注入的审批回调。需要跨重启等人答复时，再由宿主保存请求、决定和执行状态，按事项恢复。普通会话恢复日志本身不足以证明一条有副作用的命令尚未执行。[总体架构中的宿主确认与恢复](AgentOrg_总体架构建议.md)

| 能力 | 首版提供 | 后续扩展 |
| --- | --- | --- |
| 文件与命令 | `fs.read`、`fs.write`、`command.run`，按会话文件访问模式执行；宿主可取消所属命令 | 可替换文件存储和命令后端 |
| 系统进程与服务 | 预留独立的操作标识、资源目标与策略入口 | 例如 `system.service.query` 与 `system.service.change` 分别授权，目标为具体服务名 |
| 注册表、软件安装、网络 | 预留按资源类型扩展操作的接口 | 例如 `system.registry.read` 与 `system.registry.write` 分别绑定注册表处理器，安装软件或配置网络另设操作类型 |
| 管理员权限 | 完全访问沿用宿主已有权限；受限模式从宿主令牌派生 | 需要提升权限时，另接支持该能力的执行后端和显式审批 |

扩展一种系统能力时，由宿主注册操作类型、参数契约和可信处理器。例如将 `system.service.query` 绑定到接收服务名的查询函数，仍由 `policy.check` 在调用前判定权限。未注册处理器的操作返回 `UNSUPPORTED_CAPABILITY`。如果要对某个角色承诺「不能修改注册表」等系统级约束，还要限制该角色可用的通用 Shell，或换成能真正执行该约束的后端。单独禁用一个注册表工具仍会留下 PowerShell 自身的系统访问能力。

## 实施顺序与验收

管理接口的贯穿验收使用两个 Agent 和隔离工作区。先列举后端和模式，核对选择器展示后端提供的名称和简介，并为不可用项显示原因；再分别绑定只读和工作区可写模式，按两个会话标识查询，对照模型收到的描述、工具目录和实际写入结果。模拟目标目录不满足模式要求时，绑定应失败。最后连续关闭只读会话两次，确认旧会话拒绝新调用，另一个会话仍能写入自己的授权目录。

1. **先打通本机路径。** 实现会话绑定、文件读写、三种文件访问模式下的 PowerShell 作业启动与前台等待。用临时目录验证中文及带空格路径、仅新建、带版本替换、旧版本拒绝、系统拒绝访问和文件占用。版本冲突时原文件应保留。
   文件观测验收用两个会话读取同一版本，验证先写成功、后写冲突；再验证未观测只能新建、局部读取不会刷新版本、同批读取不改变已固定的修改条件。测试注入较小的每会话容量触发 LRU，检查暂停保留、重启清空和淘汰后重读。
   文件锁验收用同步事件安排 A 持锁、B 等待、C 在 A 解锁与归还引用之间登记。分别覆盖 B 正常获取、等待取消、等待超时和持锁操作抛错，断言同一目标同时最多一个请求进入文件操作，另一目标可独立完成。再依次访问大量不同目标，所有请求清理后锁表应回到初始大小。
   命令验收分别覆盖默认 PowerShell 7、显式配置的 Windows PowerShell 5.1 和所选后端缺失。对两个可用后端传入同一份包含中文、引号、带空格路径和换行的脚本，核对脚本语义及两路输出的文本。
   用复核 Agent 验证两个入口：直接写受管文件被拒，允许启动的 PowerShell 能读该文件，但自身及其普通子进程写入均被拒。核对拒绝原因及磁盘原文，再用工作区可写和显式完全访问作为对照。模拟令牌创建、Low 令牌或目录标签设置、删除拒绝项核对以及受限进程启动失败，确认均未执行原令牌回退。
2. **接入权限与审批。** 用两个模拟 Agent 和可计数的假执行器验证允许、拒绝、需要审批、取消和渠道不可用。只有被放行的原请求能使启动次数增加一次。报价 Worker 等审批时，纪要 Worker 仍能完成自己的操作。分别检查已知空集合与未知文件影响。
3. **接入工具与生命周期。** 在隔离工作区验证退出码、双输出流、输出续读、超时与取消、跨会话访问命令结果被拒。核对 Worker 与入站 MCP 实际列出的工具，验证未绑定本机能力的 MCP 连接不会发布这些工具。工具和参数用法写在各自的 description 中。
4. **有业务需求再扩展。** 跨重启审批、系统管理工具和工作区外的读取隔离分别接入。若改变模型调用方式，按固定模型、任务和权限配置评估参数合法率、纠错次数、完成情况和耗时；本设计没有进行模型效果测试。[工具使用说明](工具使用说明.md) · [项目验收场景](AgentOrg_基础用户需求.md)

### 三种权限模式的 Windows 实机验收

在宿主创建的临时工作区上分别使用默认 PowerShell 7 和显式兼容后端 5.1。宿主核对受限进程实际令牌的完整性级别、目录的强制标签，以及删除拒绝项在子目录和普通文件上的继承情况。对每个拒绝用例，先确认命令确实启动并尝试了操作，再核对访问拒绝和最终磁盘状态。

| 场景 | 操作及通过条件 |
| --- | --- |
| 从可写降到只读 | 在可写模式下创建文件，确认在该工作区能重命名和删除自有测试文件。保留另一份已知内容的文件。结束旧可写进程及其子进程，保留工作区能力 ACE、删除拒绝项和 Low 标签，在同一目录启动只读会话。读取成功，新建、覆盖、删除及重命名均被拒绝。宿主确认原名与原文仍在，拟创建及改名后的路径均不存在。 |
| 跨工作区删除 | 创建 A、B 两个各自已授权且标为 Low 的工作区，分别绑定独立能力 SID。先验证两个可写 Agent 都能删除本工作区的测试文件，再让两者互相尝试删除对方预置的文件。两次都应被拒绝，宿主读回两个目标的原文。 |
| 完全访问对照 | 以宿主原令牌对测试文件执行创建、覆盖、重命名和删除，记录当前账户的结果。显式选择完全访问模式后重复相同操作，结果应与宿主一致。 |

DSH 的降级与跨工作区删除回归用例可作对照。Agent-org 在自己的执行器上通过上述用例后，才能将三层保护标为已验证。[DSH 运行器测试](../../Penetration_agent/deepseek_harness/packages/sandbox/sandbox-windows-acl/tests/runner.spec.ts)
