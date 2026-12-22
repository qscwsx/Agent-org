# Agent Note: 工具直接调用沙箱操作接口

Status: proposed

## 已交付的单次操作

[沙箱工具脱离 WorkerRuntime](../../implemented/architecture/2026-12-20-sandbox-tool-dependencies.md)后，[装饰器和业务签名](../../implemented/architecture/2026-12-20-tool-business-signatures.md#已确定的声明方式)进一步解决了异名工具复用接口的问题。八个内置工具均由函数体调用[具名接口](../../../../src/agent_org/sandbox/operations.py)，框架提供逐次有效的凭证，沙箱按实际动作审批和执行。一个调用号只允许发起一次操作。多次操作的执行语义仍待讨论，本提案保留在讨论中。

## 迁移影响

在 `69bad93` 中，内置工具装配、沙箱会话、Harness 接入和历史恢复都依赖 `TOOL_OPERATIONS`。只把表移到 Harness 仍会要求每个工具绑定固定权限。已交付的分工如下。

- [工具目录](../../../../documents/subsystems/skills-and-plugins.md#内置工具目录)按可信声明选择包装器。沙箱根据操作接口声明确定权限类别，多个工具可以调用同一个读取接口。截图仍经专用入口执行和复核。
- [批次准备](../../../../src/agent_org/harness/sandbox_tools.py)为内置写入固定目标版本，为动态路径保留本代版本快照。自定义工具的诊断副本隐藏业务参数。读取只返回摘要时，原始回执无法通过送达核对，不建立覆盖依据。
- [投递台账](../../../../src/agent_org/harness/sandbox_delivery.py)分开保存工具名和实际动作。已有回执按旧规则补齐同名动作。恢复按原工具和调用号核对，启动、等待和完整读取按动作处理。保留可信宿主的 `SandboxSession.invoke` 及显式凭证入口 `execute`，工具调用链只使用后者。
- [独立工具](../../../../tests/test_independent_sandbox_tools.py)、[装饰器](../../../../tests/test_tool_decorator.py)和[沙箱管理](../../../../tests/test_sandbox_manager.py)用例覆盖单次操作。通用适配器仍按可信入口透传，宿主与独立调用方共用定义。

## 复用接口与组合操作的差别

一个工具连续调用多个接口还涉及以下语义，需在支持组合调用前解决。

| 场景 | 当前限制与影响 |
| --- | --- |
| 对比两个文件 | [待确认的读取](../../../../src/agent_org/sandbox/session.py)按调用号只存一份目标和版本。两个完整读取共用一个号可能返回 `REQUEST_CONFLICT`。[送达确认](../../../../src/agent_org/harness/sandbox_notifications.py)只核对外层结果的摘要值，无法分别确认两份文件。 |
| 读取后编辑 | 组合工具的内部读取不会自动满足[覆盖条件](../../../../documents/subsystems/windows-sandbox.md#文件读写)。必须明确写目标何时确定、依据哪个已确认版本，防止同批写入互相覆盖。 |
| 多次写入或启动命令 | [操作账本](../../../../src/agent_org/sandbox/journal.py)和[文件提交记录](../../../../src/agent_org/sandbox/files.py)按会话和调用号去重。[投递账本](../../../../src/agent_org/harness/sandbox_delivery.py)按 Agent、会话和调用号保存一条工具回执。组合调用要区分外层调用和每次内部操作，逐项鉴权并按策略审批。若第一项成功、第二项失败，恢复时须能核实各项结果，重试不能重复已完成的副作用。 |

## 待确定事项与验收

是否支持一个工具执行多个沙箱操作、怎样关联内部编号和外层回执，以及如何处理部分完成，仍待确定。后续若支持，需验证两次读取能独立确认、内部读取不能绕过覆盖条件、每次副作用分别审批和去重、中断后按原调用号恢复且不重复启动。
