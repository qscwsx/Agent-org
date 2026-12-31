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

## 代码审计

[代码审计 Skill](../.agents/skills/code-audit/SKILL.md) 提供环境准备、调用示例和独立测试命令。脚本读取 `src/`、`tests/` 和该 Skill 自己的 `scripts/`、`tests/`。它解析源码和内置工具清单，复用[能力层规则](../tests/check_capabilities.py)，不导入业务模块。审计由 Agent 按[项目指南](../AGENTS.md)调用，仓库没有为此安装 Git 钩子。

默认比较 `HEAD` 与当前工作区的最终内容，包含未跟踪的源码。用 `--base` 指定其他提交。脚本按规则、文件和限定名对比两份报告，重复诊断按次数比较，边界与循环还比较具体原因。局部变量和函数内导入的限定名包含所在函数或方法。例如 `m.first.x` 的告警消失时，`m.second.x` 的新增告警仍会报告。只移动行号不会产生新增项，文件或符号改名可能计为新增。

局部 `--scope` 不建全仓索引，只有显式加 `--cross-check` 才查范围外引用。没有范围限制时可用 `--all` 查看存量。循环检查对每个包含多个模块的强连通分量展示一条闭环。跨模块核对时在完整导入图中找分量，再从目标范围内的模块出发还原闭环。路径可含范围外的中间节点，不列出与目标无关的循环。

### 配置和证据

[audit.toml](../.agents/skills/code-audit/audit.toml) 使用从源码根起算的限定名。历史快照优先使用该提交的配置，配置文件引入前的提交沿用当前配置。用 `--config` 指定替代文件时两个版本共用它。

| 字段 | 作用 |
| --- | --- |
| `entries`、`public` | 显式生产入口和对外接口，包括依然需要的插件兼容路径。类入口不自动启用全部方法。 |
| `test_entries` | 在两个测试目录之外补充测试入口。测试可达性与生产可达性分开计算。 |
| `decorators`、`dynamic` | 前者列出注册装饰器，后者按调用方、目标两个限定名声明有向边。不要用动态边把所有同名方法连起来。 |
| `exclude` | 无斜线的模式按路径分段匹配，有斜线的模式按仓库相对路径匹配。默认跳过常见虚拟环境、缓存、构建目录和符号链接。`--exclude-tests` 在两个快照额外排除文件名以小写 `test` 开头的 Python 文件。 |
| `exemptions` | 以限定名为键、非空保留理由为值。仅抑制匹配的符号候选，不改变可达性或隐藏越层和循环。全仓分析会报告失效条目。 |

Ruff 检查未使用的导入和局部变量。Vulture 的同位置线索附在 AST 符号候选上。分析沿调用、引用、导入和注册关系向前遍历，只在剩余候选中按连接关系分组。基类、重写和协议方法集合用于识别可能的分派。多重继承按声明次序近似查找，结构化协议不做完整签名验证，反射、框架字段和外部调用仍需人工确认。

方法体内的裸名称按[Python 名称解析规则](https://docs.python.org/3.12/reference/executionmodel.html#resolution-of-names)跳过外层类，显式成员访问按接收者查找。实例字段可沿赋值和工厂返回注解解析。识别到 [Pydantic 字段和模型校验器](https://docs.pydantic.dev/latest/concepts/validators/)或 YAML 加载器的构造回调时，由所属类引入这些依赖，未使用的类不会因此变成入口。

分析分别从已知生产路径和测试路径追踪可能的动态分派、未知接收者和注解引用。可疑路径的下游也保留不确定性，报告以 `←` 指出上一跳。有确切测试路径但生产调用尚不能排除时，归入 `uncertain` 并附测试证据。仅凭测试中出现同名成员不能断定该方法已被测试调用。

### 报告和自动化

`--json` 输出 UTF-8 格式版本 1。先核对 `status`、`scanned`、`skipped`、`exclude_tests` 和未解析关系 `unknown`。增量报告还有 `base`、`changed_files`。每条 `findings` 给出规则、文件、行号、限定名、类型、原因、证据、直接调用方和被调用方。孤岛标识用组内最小限定名生成，成员变化后可能改变。

- `unreachable`、`local`、`test_only`、`uncertain` 分别表示未找到入口路径、局部未见路径、仅测试可达及证据不足。排除测试文件时，原本只有测试使用的符号可能转为疑似不可达。
- `reexport` 表示已发现导入的访问证据。`F401`、`F841`、`cycle`、`boundary`、`stale_exemption` 分别提示导入、局部变量、循环、边界和过期豁免问题。
- 正常返回 0。加 `--fail-on-findings` 后存在除 `reexport` 以外的发现时返回 1。输入或分析失败返回 2。当前不强制执行远端 CI。

`--graph` 指定本地 HTML 文件。实线连接直接调用和配置回调，虚线连接可能的分派。图中不绘制普通导入和纯数据引用。图内的测试开关只改变显示。报告和调用图包含仓库符号与路径，应留在本地忽略目录。

## 隔离回归

按改动范围选择[测试目录下的隔离用例](../tests/README.md)，核对实际执行结果及跳过原因。Windows 沙箱用例需要本机环境，模拟回放不能替代原生权限检查。

## 工具说明与验证

- 依据[目录约定](subsystems/skills-and-plugins.md)放置内置工具、独立 Skill 和插件。私有工具通过 [Worker 注册和撤销](subsystems/tool-usage.md#宿主如何扩展工具目录)，远端工具按 [MCP 服务选择](subsystems/mcp-client.md#从目录发现到发布)更新。独立适配器和宿主工具入口的职责见[工具调用流程](subsystems/tool-adapter.md)。
- 全项目不再新增工具之间的强制依赖。不得用 `requires_tools`、`tool_dependencies` 或等价检查要求另一工具同时注册、发布或保持启用。工具可通过插件开关成组管理，调用方可用 [`select_tools(step)`](subsystems/worker.md#运行配置与模型接入) 为每个模型步骤选择工具。已有声明仍按[快照规则](subsystems/tool-adapter.md#快照与调用资格)检查。
- 工具调用说明优先写在工具和参数的 `description` 中。工具描述写清用途、适用时机、关键限制和返回结果，参数描述写清格式、单位和默认值。只有模型还需要额外说明时，才考虑通过 `ToolSpec.instructions` 补充到系统提示词中。避免在系统提示词或 few-shot 中重复已有描述。
- 工具变更时，同步更新受影响的代码注释、Skill、README 和开发文档，使说明与实现和 Schema 一致。
- 按实际会话提供工具启用状态、权限边界和旧运行的兼容规则。分别核对受影响模式下模型收到的可用工具、Schema 和权限说明，清理过时的字段、调用方式和权限描述。
- 验证必须覆盖本次变更影响的正常调用、参数拒绝、权限限制、输出续读及状态恢复等行为，采用隔离数据、模拟接口或记录回放，不修改真实会话来测试。涉及模型调用方式的设计调整时，必须评估首次参数合法率、纠错与重复调用次数、任务完成情况以及时间和上下文开销。正确的权限拒绝单独统计，不计为基础设施故障。声称模型使用效果提升时，必须有固定模型、任务和权限配置的对照证据，静态校验与示例测试不能代替该证据。真实模型验证按用户授权范围执行。

## 模型与 Agent 运行参数

模型和 Agent 的项目默认值统一在 [configuration.py](../src/agent_org/harness/configuration.py) 定义。不同模型或角色需要不同默认值时，在该文件内分组。Router、宿主和 Worker 按需读取，避免在循环、重试逻辑、SDK 调用或提示词中重复写死数值。调整项目默认值只改这份文件。排查实际取值时，还要检查启动进程的环境变量和调用方显式传入的参数。

### 模型步骤、请求重试与工具纠错

[AgentLoop](../src/agent_org/harness/agent_loop/loop.py) 在构造时读取下表中的环境变量。[配置读取函数](../src/agent_org/harness/configuration.py)先去掉首尾空白。未设置或去掉空白后为空时使用项目默认值，非空值优先，格式或范围非法时抛出 `ValueError`。已构造的循环保留读到的值，`ConversationSession.run()` 每个回合新建循环。

| 环境变量 | 默认来源 | 覆盖值含义 |
| --- | --- | --- |
| `PA_MODEL_STREAM_ATTEMPTS` | [`1 + MODEL_MAX_RETRIES`](../src/agent_org/harness/model/stream_policy.py) | 单个模型步骤的总尝试次数，必须为正整数，**包含首次请求**。设为 `1` 即不重试。 |
| `PA_MODEL_STREAM_RETRY_DELAYS` | `STREAM_RETRY_DELAYS` | 逗号分隔的有限非负秒数。按重试顺序选取，列表用完后重复最后一项。 |
| `PA_MODEL_MAX_RETRY_AFTER_SECONDS` | `MAX_RETRY_AFTER_SECONDS` | 允许采纳的服务端 `Retry-After` 秒数上限，须为有限非负数。响应头为正数且不超过上限时，取它与当次重试间隔的较大值。设为 `0` 忽略该响应头。 |
| `PA_TOOL_FORMAT_RETRY_LIMIT` | `TOOL_FORMAT_RETRY_LIMIT` | 同名工具连续出现格式拒绝的轮数上限，必须为正整数。达到上限即停止，计数规则见[参数校验与纠错](subsystems/tool-adapter.md#参数校验与纠错)。 |

`MAX_MODEL_STEPS` 限制一次运行的模型步骤数，循环在新步骤开始前直接检查该配置，没有对应的环境变量。它与单步请求预算、工具纠错计数分别生效。各类上限的退出行为见[运行终止与异常结算](subsystems/worker.md#运行终止与异常结算)。

### 超时与模型请求参数

- [CancellableStream](../src/agent_org/harness/model/cancellable_stream.py) 的首个有效片段、后续空闲和关闭等待期限分别取显式传入的 `first_chunk_timeout`、`idle_chunk_timeout`、`close_timeout`。参数为 `None` 时依次查对应的环境变量和项目默认值。三项环境变量分别为 `PA_MODEL_FIRST_CHUNK_TIMEOUT_SECONDS`、`PA_MODEL_IDLE_CHUNK_TIMEOUT_SECONDS`、`PA_MODEL_STREAM_CLOSE_TIMEOUT_SECONDS`，须为有限正秒数。
- [ProtocolModel](../src/agent_org/harness/model/protocol_model.py) 的请求超时由构造参数 `timeout` 指定，省略时取 `REQUEST_TIMEOUT_SECONDS`。单次请求的 `max_tokens` 优先于实例的 `default_max_tokens`，后者默认取 `MAX_OUTPUT_TOKENS`。均未指定时，[Messages 协议](../src/agent_org/harness/model/protocols/messages.py)使用 `MESSAGES_MAX_OUTPUT_TOKENS`。仅当 `SAMPLING_TEMPERATURE` 非 `None` 时写入 `temperature`。
- 上下文窗口按[上下文用量规则](subsystems/worker.md#运行配置与模型接入)解析，`PA_CONTEXT_WINDOW` 优先于模型实例提供的窗口。

部分默认值在模块导入或函数定义时确定。修改配置文件后重启宿主，并在实际启动环境中核对覆盖项。例如，若设置了 `PA_MODEL_STREAM_ATTEMPTS=2`，即使提高 `MODEL_MAX_RETRIES`，循环在每个模型步骤中仍最多尝试两次，含首次请求和一次重试。

## 多任务验收

改动派工、确认或恢复逻辑时，用报价和会议纪要两个并行事项验证。报价 Worker 等用户选择税费口径期间，纪要 Worker 应能继续工作。用户确认报价口径后，宿主应能在重启后找回该决定并唤醒报价任务，纪要的发送授权仍按其自身记录处理。
