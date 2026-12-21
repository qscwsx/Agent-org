# Agent Note: 工具参数校验与纠错

Status: proposed

## 问题

字段校验来自工具自身的签名、注解或远端 Schema，但仅靠公共错误提示，模型可能知道字段有误却无法构造可重试的参数。

`84071ce`（2026-12-16）记录了将调用校验移出适配器的方案。`97f3b91` 进一步明确由每个工具维护参数约束和纠错提示，通用规则可共享。目标分工与验收条件如下，尚无逐工具的校验和纠错接口。

## 已交付范围与待迁移职责

[宿主](../../../../documents/subsystems/host.md)管理 Worker 身份，[WorkerRuntime](../../../../src/agent_org/harness/runtime.py)负责私有工具的注册、撤销和替换。[工具适配器](../../../../documents/subsystems/tool-adapter.md)已按步骤提供快照和路由。当前运行时从原绑定注入[沙箱凭证](../../../../documents/subsystems/windows-sandbox.md#绑定与调用标识)。上层按次传入凭证的目标见[工具适配器的职责与凭证传递](2026-12-16-tool-adapter-boundary.md)。

[`ToolAdapter.before_tool_batch()`](../../../../src/agent_org/harness/capabilities/tools/adapter.py)集中调用 `validate_call()`，扩展和派发器还会复查部分字段和参数结构。`AgentLoop` 已检查调用 ID 和名称，根据预校验拒绝的 ID 统计错误。[`ToolSpec`](../../../../src/agent_org/harness/capabilities/tools/contracts.py) 尚未提供本方案的工具校验入口。

## 设计方案

工具的校验入口与业务执行入口分开。校验入口接收本次调用的参数和本步发布的工具定义，在进入批次准备和业务执行之前返回校验结果。即使缺少必填参数，工具也能给出具体的修正方法。

- **参数规则。** 每个工具使用自身的 Schema 描述类型、必填字段、枚举和范围。常规约束可以直接复用公共校验函数。参数之间的依赖、互斥等特殊规则由工具补充。
- **纠错提示。** 工具指出出错字段、收到的值或结构、期望格式和修正方法。能确定正确用法时，提供一份完整的参数示例。示例遵循本步的普通或严格参数格式，只引用当前 Worker 可见的能力，省略凭证和敏感输入。
- **复用方式。** 简单工具可以直接使用依据自身 Schema 和字段说明生成的反馈。特殊提示由工具自行覆盖。MCP 代理使用对应远端工具发布的 Schema 和描述。新增工具无需在 AgentLoop 或 ToolAdapter 中添加按工具名判断的分支。

### 预期的纠错示例

下表采用启用了用途扩展的普通参数模式。假设当前目录已发布 `office/excel-analysis`，且作业 1、2 均可见。错误码可以统一，错误信息和正确示例由相应工具提供。严格模式按本步 Schema 补全可选字段，例如 `wait_job` 示例中未指定的 `wait_timeout_ms` 会编码为 `null`。

| 工具 | 收到的参数 | 工具返回的修正提示 | 可供模型重试的完整参数 |
| --- | --- | --- | --- |
| [powershell](../../../../src/agent_org/harness/capabilities/tools/builtin/shell/powershell.py) | `{"command":"Get-ChildItem","yield_time_ms":1000,"purpose":"查看当前目录"}` | 缺少 `$.timeout_ms`。请用正整数指定命令最长执行时间，单位为毫秒。`yield_time_ms` 只控制本次前台等待时间。 | `{"command":"Get-ChildItem","yield_time_ms":1000,"timeout_ms":30000,"purpose":"查看当前目录"}` |
| [skill](../../../../src/agent_org/harness/capabilities/tools/builtin/common/skill.py) | `{"query":"office/excel-analysis"}` | 将 `$.query` 改为 `$.name`。只传目录中的准确名称，无需 `purpose`。 | `{"name":"office/excel-analysis"}` |
| [wait_job](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/wait_job.py) | `{"job_ids":[1,2],"wait_mode":"first","purpose":"等待任一作业完成"}` | `$.wait_mode` 收到了 `first`。等待任一作业完成用 `any`，等待全部完成用 `all`。 | `{"job_ids":[1,2],"wait_mode":"any","purpose":"等待任一作业完成"}` |

目前三个错误都会触发 `INVALID_TOOL_ARGUMENTS`。公共校验器分别报告 `$.timeout_ms` 缺失、`$.query` 多余且 `$.name` 缺失、`$.wait_mode` 不在枚举内。上表的具体修正方法和可重试参数尚未自动生成。已有的[严格格式示例渲染](../../../../src/agent_org/harness/capabilities/tools/documentation.py) 处理工具说明和 Skill 正文中的 `tool-example`，不处理运行时错误。

### 目标调用流程

`AgentLoop` 解析模型返回的调用，核对调用 ID，按本步快照找到目标工具并调用其校验入口。快照中没有该名称时，AgentLoop 返回未知工具错误。工具拒绝参数时，AgentLoop 将原调用 ID 与工具给出的纠错信息配对，反馈给模型并统计纠错轮次。`ToolAdapter` 负责提供工具列表与 Schema、组织通过校验的调用进入批次准备、路由执行并转交结果。Worker 在执行前复核调用资格，沙箱和外部服务核验具体操作权限。

```mermaid
flowchart TD
    A[ToolAdapter 提供本步工具快照] --> B[AgentLoop 发送工具定义并接收模型调用]
    B --> Q{AgentLoop 按快照查找目标工具}
    Q -->|未找到| U[返回未知工具错误]
    U --> R
    Q -->|已找到| C{目标工具校验自己的参数}
    C -->|不合法| D[目标工具返回字段错误和修正示例]
    D --> R[AgentLoop 关联调用 ID 并记录纠错轮次]
    C -->|合法| T[可信上层随调用按需传入凭证]
    T --> E[ToolAdapter 组织批次准备并路由调用]
    E --> F{WorkerRuntime 和 ToolScope 复核当前调用资格}
    F -->|已撤权或取消| G[返回未执行结果]
    F -->|仍然有效| H[调用具体工具函数]
    H --> I{工具是否需要沙箱}
    I -->|否| J[工具自行执行或调用远端服务]
    I -->|是| K[工具透传本次凭证，缺失时也调用沙箱]
    K --> L{沙箱核验凭证、绑定、操作权限及审批结果}
    L -->|允许| M[沙箱执行操作]
    L -->|拒绝| N[返回权限拒绝]
    G --> O[ToolAdapter 返回对应调用结果]
    J --> O
    M --> O
    N --> O
    O --> P[AgentLoop 按原批次顺序合并结果]
    R --> P
```

## 兼容约束与风险

- 模型调用与宿主直接调用须在批次准备前使用同一个工具校验入口。直接调用保留等价的标识检查，不经过模型循环的纠错计数。
- 校验通过后，输入扩展只提取扩展字段，不再重复校验，业务函数不接收这些字段。派发器仍需查找实际函数，处理工具被撤下的情况。未装用途扩展的直接调用对非字典参数有“工具格式错误”的兼容反馈，迁移时需核对其调用方。
- 工具校验成功与执行准入分别判断。迁移不能绕开[重复批次、步骤过期、准备期间撤权和重绑检查](../../../../documents/subsystems/tool-adapter.md#批次准备与派发)。错误示例可能泄露敏感参数或引用已撤销的能力，须按本步定义过滤。

## 待迁移清单

| 序号 | 待迁移职责 | 目标位置 |
| --- | --- | --- |
| 1 | 按本步 Schema 及工具特有的参数关系校验输入 | 具体工具的校验入口 |
| 2 | 解析模型调用，检查调用 ID 非空、同批唯一，按本步快照解析工具名 | AgentLoop |
| 3 | 按本步工具定义检查 `purpose` 等扩展字段，保留 `skill` 的单参数接口 | 各工具复用公共字段检查 |
| 4 | 拒绝模型在业务参数中伪造 `auth` 等宿主保留字段 | 工具校验入口复用公共保留字段检查，可信上层单独传入的凭证由对应后端核验 |
| 5 | 指出错误字段、期望格式和修正方法，给出适用于该工具的示例 | 具体工具 |
| 6 | 调用工具校验入口，仅将通过项交给适配器，按原调用 ID 合并结果并记录纠错轮次 | AgentLoop |
| 7 | 核对 Worker、工具作用域与快照归属 | WorkerRuntime、ToolScope，复用 Host 的身份登记 |
| 8 | 复核撤权、取消、绑定换代、步骤过期和重复批次，登记在途调用 | WorkerRuntime、ToolScope、相应执行后端 |

第 7、8 项迁移的是现有检查的职责归属。工具声明的依赖和保留字段冲突仍在[生成快照时](../../../../src/agent_org/harness/capabilities/tools/snapshot.py)检查。

## 验收条件

[现有用例](../../../../tests/README.md#宿主与工具)的计数不覆盖扩展和派发阶段的重复检查。迁移后应监测每个工具的校验入口，确认每次调用只校验一次。

1. 沿用[混合批次和撤权回归](../../../../tests/test_shared_tools.py)。错误调用不会进入准备钩子或执行函数，合法调用仍能执行，所有回执按原编号和顺序配对。补测同名工具同批多次出错只计一轮、纠正后清零，以及达到上限时保留整批回执。
2. 在现有 [Skill 参数与混合批次回归](../../../../tests/test_internal_tools.py)基础上，分别回放[纠错示例](#预期的纠错示例)中的三个错误。核对每个工具返回的字段路径、原因和修正示例，并用示例重试。普通和严格模式都应通过对应工具的校验。伪造凭证和错误扩展字段必须在执行前被拒绝。
3. 沿用[跨 Worker 凭证隔离](../../../../tests/test_shared_tools.py)和[准备后取消与重绑](../../../../tests/test_shared_tools.py)用例。旧调用仍会被拦截。正确的权限拒绝单独统计，不计为格式错误或基础设施故障。
4. 直接调用、[输出续读](../../../../tests/test_sandbox_harness.py)和[会话恢复](../../../../tests/test_sandbox_harness.py)仍遵守原作用域与回执归属。用[固定报价回放](../../../../tests/test_sandbox_harness.py)对照首次参数合法率、纠错次数、重复启动、完成情况、耗时及上下文开销。该回放预设缺参和纠正动作，只能验证固定输入下的行为。评估模型实际纠错效果另需固定模型、任务和权限配置做对照。
