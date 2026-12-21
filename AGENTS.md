# Agent-org 项目指南

Agent-org 面向多任务协作。当前 Host 在同一进程内创建和回收 Worker，Router 仅接入启停。目标理解、智能派工、跨事项决定和交付版本管理仍在设计中。

## 编码规范

新增或修改代码前，必须阅读并遵守[编码规范](documents/core-guidelines/README.md)。

## 文档规范

新增、修改、重构、迁移或审查项目文档前，必须阅读并遵守[文档管理规范](documents/AGENTS.md)。日常文档工作使用 [`doc-writing`](.agents/skills/doc-writing/SKILL.md) Skill。

## 开发入口

- 从项目根目录将 `src` 加入 `PYTHONPATH` 后运行 `python -m agent_org`。[Host](src/agent_org/host/application.py) 统一启动能力管理器、沙箱和 Router，按需创建和回收 Worker。工具调用使用 `host.tools`。参见[宿主启动与生命周期](documents/现有架构_宿主启动与生命周期.md)。
- 从[文档导航](documents/README.md)查找需求、现行架构、接入方案和开发说明。从[设计记录](.agents/notes/README.md)查找提案、决定和取舍。仓库内引用使用相对 Markdown 链接。
- 修改用户可见行为时，先找到对应的需求和验收场景，再确定改动属于 Router、宿主还是 Worker。基础用户需求和多任务协作方案的位置见[本地需求与设计](documents/README.md#本地需求与设计)。
- Python Worker 的执行与恢复代码位于 `src/agent_org/harness/`。[ConversationSession](src/agent_org/harness/session.py) 管理单个 Worker 的回合与恢复，[AgentLoop](src/agent_org/harness/agent_loop/loop.py) 驱动该回合内的模型和工具调用。

### 工具说明与验证

- 内置工具及清单放在 [harness/capabilities/tools/builtin/](src/agent_org/harness/capabilities/tools/builtin/)。独立 Skill 统一放在 [harness/capabilities/skills/](src/agent_org/harness/capabilities/skills/)，插件统一放在 [harness/capabilities/plugins/](src/agent_org/harness/capabilities/plugins/)。插件的工具和 Skill 随插件存放。详见[目录约定](documents/现有架构_Skill与插件目录.md)和[工具使用说明](documents/现有架构_工具使用说明.md)。
- 私有工具通过 `WorkerRuntime.register_tools()` 注册，使用返回的函数撤销。MCP 客户端通过 `WorkerRuntime.replace_tool_set()` 更新本 Worker 获准的远端工具。共享的 `ToolAdapter` 负责工具快照、参数校验和调度。
- 工具调用说明优先写在工具和参数的 `description` 中。工具描述写清用途、适用时机、关键限制和返回结果，参数描述写清格式、单位和默认值。只有模型还需要额外说明时，才考虑通过 `ToolSpec.instructions` 补充到系统提示词中。避免在系统提示词或 few-shot 中重复已有描述。
- 工具变更时，同步更新受影响的代码注释、Skill、README 和开发文档，使说明与实现和 Schema 一致。
- 按实际会话提供工具启用状态、权限边界和旧运行的兼容规则。分别核对受影响模式下模型收到的可用工具、Schema 和权限说明，清理过时的字段、调用方式和权限描述。
- 验证必须覆盖本次变更影响的正常调用、参数拒绝、权限限制、输出续读及状态恢复等行为，采用隔离数据、模拟接口或记录回放，不修改真实会话来测试。涉及模型调用方式的设计调整时，必须评估首次参数合法率、纠错与重复调用次数、任务完成情况以及时间和上下文开销；正确的权限拒绝单独统计，不计为基础设施故障。声称模型使用效果提升时，必须有固定模型、任务和权限配置的对照证据，静态校验与示例测试不能代替该证据；真实模型验证按用户授权范围执行。

## 模型与 Agent 运行参数

- 所有可调的模型和 Agent 运行数值统一在同一个项目配置文件中定义，包括每次任务的最大运行轮数、模型请求的最大重试次数、重试间隔、请求超时、最大输出 token 数和采样温度。不同模型或角色需要不同取值时，在该文件内分组配置。
- Router、宿主和 Worker 从这份配置读取各自需要的参数。默认值只在配置文件中定义一次，避免在循环、重试逻辑、SDK 调用或提示词中写死数值。调整任一参数应只需修改该配置文件。

## 多任务验收

改动派工、确认或恢复逻辑时，用报价和会议纪要两个并行事项验证。报价 Worker 等用户选择税费口径期间，纪要 Worker 应能继续工作。用户确认报价口径后，宿主应能在重启后找回该决定并唤醒报价任务，纪要的发送授权仍按其自身记录处理。

## Git 提交与验证环境

- 每轮修改前必须先检查 Git 工作区和暂存区；如有未提交改动，先核对范围并提交为本轮修改前的基线，再开始新修改。保留已有工作，不覆盖或混淆其他改动；密钥、真实会话、运行数据和临时产物仍不得加入提交。
- 合理控制 Git 提交粒度。每次提交应围绕一个明确且逻辑完整的修改目标，包含该目标所需的代码、测试、配置和文档变更。相互独立的改动应分别提交，不得将无关改动合并提交，也不得为限制提交规模而机械拆分具有紧密依赖关系的改动。大型变更应提前规划提交边界，每次提交原则上应保持项目可运行并通过相关验证。
- 每轮实现、相关文档与必要验证全部完成后，必须将本轮改动提交到 Git，并在完成说明中报告提交号与验证结果。提交前检查差异和暂存范围，提交后确认工作区状态；日常本地提交无需重复征求确认，推送远端按用户要求执行。
- 不将密钥、真实聊天记录、运行数据或临时测试产物加入提交。
- 验证使用隔离数据或模拟接口；不要为验证界面而向真实会话发送消息、调用模型或启动任务。

## 架构讨论与设计记录

- 讨论架构、模块职责或关键接口时，使用 `architecture-discussion` Skill，先查阅相关现行文档和设计记录。没有记录时以代码和权威文档为依据，不凭空补写历史。
- 区分当前实现、已确认的决定、提案和备选建议。用户明确确认有长期价值的阶段性结论后，主动创建或更新对应记录。未经授权不得实施方案、扩大范围、改变既有决定或公开私有资料。
- 创建、更新、核对或归档记录时，使用 [`manage-agent-notes`](.agents/skills/manage-agent-notes/SKILL.md) Skill，遵守[设计记录维护规则](.agents/notes/AGENTS.md)。删除已有记录须经用户明确同意。
- 按实际实现及验证结果，在同一次变更中同步更新受影响的现行架构和子系统文档。尚未实施的设计不得写成当前行为。
