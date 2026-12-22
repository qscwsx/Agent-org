# Agent Note: 工具直接调用沙箱操作接口

Status: proposed

## 目标与顺序

优先让沙箱提供文件、命令和作业接口。已确定由工具函数体显式调用所需接口，框架提供绑定本次凭证的受限接口，沙箱按实际操作鉴权。以 [`read_file` 和 `read_document` 的声明示例](2026-12-20-tool-business-signatures.md#已确定的声明方式)为例，两者都调用 `sandbox.read_file`。沙箱无需登记上层工具名，新增只用已有能力的工具时，改动应留在工具侧。

本议题承接[沙箱工具脱离 WorkerRuntime](../../implemented/architecture/2026-12-20-sandbox-tool-dependencies.md)。该项已经交付，仍使用按名称转发的入口。本次只评估迁移影响，接口尚未实施。[工具业务签名与装饰器](2026-12-20-tool-business-signatures.md)排在接口迁移之后。多平台后端、工具可用性提示和新增业务工具另行讨论。

## 当前耦合与必须同步的改动

以 `69bad93` 为基准，四个源文件定义、使用或转引同一张 `TOOL_OPERATIONS` 表。迁移后，工具名用于发布，调用号用于配对回执，沙箱动作标识用于审批和核对原操作，权限类别用于查策略。把旧表搬到 Harness 仍会为每个工具指定一个固定权限类别，无法表达先读后写等组合操作。

| 位置 | 当前用途 | 迁移要求 |
| --- | --- | --- |
| [沙箱会话](../../../../src/agent_org/sandbox/session.py) | `_operation` 按工具名查权限，`_invoke` 决定审批、登记与回执处理，`_execute` 再按名称执行 | 由具体接口确定动作和权限类别，共用凭证准入、资源边界检查、审批、去重与结算。保留[五类权限](../../../../src/agent_org/sandbox/contracts.py)及策略配置。读取输出和取消作业同属 `command.control`，审批仍须区分动作。 |
| [内置工具装配](../../../../src/agent_org/harness/capabilities/tools/builtin/__init__.py) | 凭工具名是否在表中选择包装器，同时决定独立目录的成员 | 从可信工具定义识别沙箱依赖。保留清单、插件开关和独立目录。未挂载、缺凭证或无权限时仍列出已启用工具。 |
| [Harness 沙箱接入](../../../../src/agent_org/harness/sandbox_tools.py) | 用表生成本步权限说明、选择单项入口，且要求请求的动作名与外层工具名相等 | 按已匹配的可信定义提供本次可用的操作接口。保留原工具身份和调用号，允许接口名与工具名不同。模型说明分别依据本步可见工具和沙箱报告的权限，不能把组合工具概括成单一权限。 |
| [会话恢复](../../../../src/agent_org/harness/session.py) | `_settle_tool_results` 经 `sandbox_tools.OPERATIONS` 判断是否暂缓补齐、查询原回执或标记取消 | 按原调用归属和已有回执恢复。兼容没有新标记的旧检查点，以及先恢复历史、后挂载沙箱的顺序。仅查当前启用目录会漏掉已经停用的工具。不得重发命令。 |

### 接口和调用方

- [八个内置工具](../../../../documents/subsystems/windows-sandbox.md#沙箱工具与权限操作)都经 [Invoke](../../../../src/agent_org/harness/capabilities/tools/builtin/arguments.py) 传入名称和参数字典。[包装器](../../../../src/agent_org/harness/capabilities/tools/builtin/sandbox.py)与八个工具要一起迁移。保留业务字段、默认值、用途、输出格式、命令超时选项和调度屏障。
- 建议复用[现有批次钩子](../../../../src/agent_org/harness/capabilities/tools/batch.py)管理接口的有效期，由绑定层携带目标、凭证和调用号。禁止按模型输入任意查找会话方法，工具不能取得会话管理或自行补凭证的入口。缺失、跨会话和失效凭证仍由沙箱处理。
- `view_image` 走独立的[截图读取路径](../../../../src/agent_org/harness/capabilities/tools/builtin/common/view_image.py)，但沙箱的 `read_image_bytes` 借用 `_operation('read_file', …)`。改用沙箱自身的读取权限检查。保留投递时复核、拒绝后禁止回退本机读取、截图不建立文本写入版本的行为。
- [管理器测试](../../../../tests/test_sandbox_manager.py)直接调用 `SandboxSession.execute` 和 `invoke`。前者接收逐次凭证，后者自行使用本代身份。建议先迁移工具调用链，单独核对旧入口的调用方及兼容期，避免让工具借用宿主身份。

### 工具改名也会影响的功能

即使只调用一次沙箱，也要检查表以外的名称判断。建议把文件和作业的准备、送达及恢复依据放在实际操作和原调用记录中。保留外层工具名供历史配对，避免把新接口名直接写入旧账本。

- **文件读写依赖版本确认**。接入层只对 `write_file` 提前固定版本，只对 `read_file` 的原回执确认读取。新工具复用文件接口时也要知道写入目标及完整读取结果是否送达。返回摘要的工具不能让模型获得覆盖原文件的依据。
- **后台作业的补送和脱敏依赖工具名**。[作业接入](../../../../src/agent_org/harness/sandbox_tools.py)处理短编号、交互编号、输出游标、等待让出执行名额和中断。[投递账本](../../../../src/agent_org/harness/sandbox_delivery.py)按 `powershell`、`wait_job` 识别待补送结果，[诊断日志](../../../../src/agent_org/harness/log/tool_arguments.py)按 `write_stdin` 遮蔽输入。复用这些接口时也要保留对应行为，避免丢失回执或记录输入正文。

## 复用接口与组合操作的差别

建议先迁移现有八个工具，用一个名称不同的测试工具复用读取接口，证明沙箱已脱离工具目录。一个工具连续调用多个接口还涉及以下语义，需在支持组合调用前解决。

| 场景 | 当前限制与影响 |
| --- | --- |
| 对比两个文件 | [待确认的读取](../../../../src/agent_org/sandbox/session.py)按调用号只存一份目标和版本。两个完整读取共用一个号可能返回 `REQUEST_CONFLICT`。[送达确认](../../../../src/agent_org/harness/sandbox_notifications.py)只核对外层结果的摘要值，无法分别确认两份文件。 |
| 读取后编辑 | 组合工具的内部读取不会自动满足[覆盖条件](../../../../documents/subsystems/windows-sandbox.md#文件读写)。必须明确写目标何时确定、依据哪个已确认版本，防止同批写入互相覆盖。 |
| 多次写入或启动命令 | [操作账本](../../../../src/agent_org/sandbox/journal.py)和[文件提交记录](../../../../src/agent_org/sandbox/files.py)按会话和调用号去重。投递账本按 Agent、会话和调用号保存一条工具回执。组合调用要区分外层调用和每次内部操作，逐项鉴权并按策略审批。若第一项成功、第二项失败，恢复时须能核实各项结果，重试不能重复已完成的副作用。 |

**待确定的范围**是首轮迁移是否同时支持一个工具执行多个沙箱操作。先完成单次操作可以保留现有调用号、回执和版本规则。若同时支持组合操作，须一并确定内部操作标识、原结果送达与部分失败的处理方式。接口定义本身不保证多步操作具有事务性。

## 可沿用的边界

通用 [ToolAdapter](../../../../src/agent_org/harness/capabilities/tools/adapter.py) 已能转发逐次凭证和调用上下文。[Worker 挂载](../../../../src/agent_org/harness/runtime.py)与模型回合可以继续使用可信定义标记。保留这些约定时，预计无需改动普通函数、MCP 授权、AgentLoop 调度、Host 后端选择及 Windows 文件和进程执行器。沙箱内部如何复用权限检查、是否使用装饰器留给实现阶段。

## 实施时的验收

1. 核对[独立接入](../../../../tests/test_independent_sandbox_tools.py)和[宿主接入](../../../../tests/test_sandbox_harness.py)的八项结果。新增不同名的测试工具只改工具定义即可读取，沙箱无需新增映射。工具退出后接口失效，两个会话并发使用相同调用号仍各自隔离。
2. 覆盖无绑定、错误凭证、跨代、审批拒绝、截图拒绝、同批写入、暂停重绑和[并发撤销](../../../../tests/test_shared_tools.py)。核对作业编号、连续输出游标、中断补送、旧检查点恢复和单次执行。保留原审批动作及账本识别旧请求所需的字段。
3. 六个测试文件直接导入旧表。上述独立与宿主测试须替换模拟入口及按名称转发的断言。[能力目录](../../../../tests/test_capability_manager.py)、[内置工具](../../../../tests/test_internal_tools.py)、[工具作用域](../../../../tests/test_tool_scope.py)和 [MCP 混合目录](../../../../tests/test_mcp_client.py)改用独立的预期目录核对注册结果。运行隔离回归、Windows 原生用例和固定报价回放。
4. 交付时同步[内置工具目录](../../../../documents/subsystems/skills-and-plugins.md#内置工具目录)、[沙箱调用](../../../../documents/subsystems/windows-sandbox.md#绑定与调用标识)、[适配器接入](../../../../documents/subsystems/tool-adapter.md#直接接入沙箱)、[后台作业](../../../../documents/subsystems/background-jobs.md#工具快照与短编号)和[会话恢复](../../../../documents/subsystems/worker.md#补齐缺失的工具回执)中受到影响的说明。
