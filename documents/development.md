# Agent-org 开发与验收

新增或修改代码时遵守[编码规范](core-guidelines/README.md)。改动涉及工具、运行参数或多任务协作时，查阅下方对应章节。

## 开发入口

- [系统架构](architecture.md)说明运行流程和模块边界。启动及回收顺序见[宿主生命周期](subsystems/host.md)。
- 修改用户可见行为时，先找到对应的需求和验收场景，再确定改动属于 Router、宿主还是 Worker。基础用户需求和多任务协作方案的位置见[本地需求与设计](README.md#本地需求与设计)。
- Python Worker 的执行与恢复代码位于 [Harness](../src/agent_org/harness/)。[ConversationSession](../src/agent_org/harness/session.py) 管理单个 Worker 的回合与恢复，[AgentLoop](../src/agent_org/harness/agent_loop/loop.py) 驱动该回合内的模型和工具调用。

## 启动项目

在安装了 [Python 依赖](../src/agent_org/harness/requirements.txt) 的环境中，从仓库根目录运行。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
python -m agent_org
```

默认启动共享能力、沙箱管理器和 Router。Worker 按需打开。当前命令行会等待回车或中断，标准输入关闭时也会退出。可以重复传入 `--worker` 预先打开指定身份，或用 `--check` 在组件启动后立即收尾。例如以下命令检查两个 Worker 的初始化和关闭。

```powershell
$stateDirectory = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
python -m agent_org --sandbox-directory "$stateDirectory" --worker 报价 --worker 纪要 --check
```

`--worker` 只按 ID 创建运行时，不绑定工作区，也不启动模型回合。`--check` 仍会打开私有状态目录，默认路径为 `~/.agent-org/sandbox`。同一目录只交给一个宿主，且须与受管工作区分开。隔离验证应指定独立的临时目录，以免触发已有绑定的恢复。

## 隔离回归

按改动范围选择[测试目录下的隔离用例](../tests/README.md)，核对实际执行结果及跳过原因。Windows 沙箱用例需要本机环境，模拟回放不能替代原生权限检查。

## 工具说明与验证

- 依据[目录约定](subsystems/skills-and-plugins.md)放置内置工具、独立 Skill 和插件。私有工具通过 [Worker 注册和撤销](subsystems/tool-usage.md#宿主如何扩展工具目录)，远端工具按 [MCP 服务选择](subsystems/mcp-client.md#从目录发现到发布)更新。共享适配器的职责见[工具调用流程](subsystems/tool-adapter.md)。
- 工具调用说明优先写在工具和参数的 `description` 中。工具描述写清用途、适用时机、关键限制和返回结果，参数描述写清格式、单位和默认值。只有模型还需要额外说明时，才考虑通过 `ToolSpec.instructions` 补充到系统提示词中。避免在系统提示词或 few-shot 中重复已有描述。
- 工具变更时，同步更新受影响的代码注释、Skill、README 和开发文档，使说明与实现和 Schema 一致。
- 按实际会话提供工具启用状态、权限边界和旧运行的兼容规则。分别核对受影响模式下模型收到的可用工具、Schema 和权限说明，清理过时的字段、调用方式和权限描述。
- 验证必须覆盖本次变更影响的正常调用、参数拒绝、权限限制、输出续读及状态恢复等行为，采用隔离数据、模拟接口或记录回放，不修改真实会话来测试。涉及模型调用方式的设计调整时，必须评估首次参数合法率、纠错与重复调用次数、任务完成情况以及时间和上下文开销。正确的权限拒绝单独统计，不计为基础设施故障。声称模型使用效果提升时，必须有固定模型、任务和权限配置的对照证据，静态校验与示例测试不能代替该证据。真实模型验证按用户授权范围执行。

## 模型与 Agent 运行参数

- 所有可调的模型和 Agent 运行数值统一在同一个项目配置文件中定义，包括每次任务的最大运行轮数、模型请求的最大重试次数、重试间隔、请求超时、最大输出 token 数和采样温度。不同模型或角色需要不同取值时，在该文件内分组配置。
- Router、宿主和 Worker 从这份配置读取各自需要的参数。默认值只在配置文件中定义一次，避免在循环、重试逻辑、SDK 调用或提示词中写死数值。调整任一参数应只需修改该配置文件。

## 多任务验收

改动派工、确认或恢复逻辑时，用报价和会议纪要两个并行事项验证。报价 Worker 等用户选择税费口径期间，纪要 Worker 应能继续工作。用户确认报价口径后，宿主应能在重启后找回该决定并唤醒报价任务，纪要的发送授权仍按其自身记录处理。
