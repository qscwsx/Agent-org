# Agent-org 总体架构

一个 [Host](subsystems/host.md) 在同一进程内管理多个 Worker。调用方选择 Worker、提供模型和会话记录，显式发起回合。[Router](../src/agent_org/router/runtime.py) 只记录启停状态，不参与任务分配或回合执行。

## 能力层必须遵循的原则

1. **CapabilityManager 只负责流程协调、数据传递和生命周期管理。** 它安排组件的调用顺序，传递定义、标识和结果，负责资源交接、失败回滚和释放。
2. **各组件内部的业务判断、解析、校验和执行必须由该组件自行完成。** 禁止把清单规则、正文解析、权限判断、参数校验或具体工具执行集中到协调器中。
3. 能力层的全部模块和接口都不得依赖上层具体实现。禁止导入、创建、接收、持有、返回或调用 Host、WorkerRuntime、WorkerTools 等上层对象。类型注解、延迟导入和隐藏在回调中的具体依赖同样受限。注册定义、闭包和绑定方法不得携带上层实例。需要由会话处理的 Skill 和 MCP 请求只返回数据。
4. 能力层内部只有 CapabilityManager 能协调同级组件。组件不得构造、调用或持有同级组件，也不得回调协调器。共享数据结构、无状态函数和组件自己的内部实现可以复用。独立导入一个组件时，包入口不得顺带加载其他管理器。
5. 每个 Host 只能拥有一个 CapabilityManager、一对 SkillManager 和 PluginManager、一份公共 ToolRegistry。各 Worker 共用这些实例。不同 Host 各自独立。私有工具视图、连接和执行状态按会话隔离。

[自动检查](../tests/check_capabilities.py)覆盖能力层依赖、协调器调用范围和类规模。[隔离用例](../tests/test_capability_boundaries.py)验证导入、单实例和独立适配器，检查命令及限制见[架构回归](../tests/README.md#能力层边界)。

## 资源归属

| 归属 | 职责与依赖 |
| --- | --- |
| 宿主 | 持有 Worker 名册和历史路径索引，管理 [CapabilityManager](../src/agent_org/harness/capabilities/manager.py)、可选的沙箱管理器和 Router。能力管理器协调公共目录的装配。宿主创建共享的 [WorkerTools](../src/agent_org/harness/worker_tools.py) 入口。 |
| Worker | [WorkerRuntime](../src/agent_org/harness/runtime.py) 引用公共定义，在自己的作用域内保存私有工具、插件开关、Skill 激活状态和执行绑定。每个 Worker 同时只能运行一个回合。 |
| 会话 | [ConversationSession](subsystems/worker.md) 管理消息历史、检查点和上下文策略，调用 AgentLoop 驱动单个回合。历史路径归属由所属宿主核对。 |
| 执行后端 | [Windows 沙箱](subsystems/windows-sandbox.md)按工作区绑定核对文件与命令权限。[MCP 客户端](subsystems/mcp-client.md)按 Worker 管理服务连接和工具选择。两者分别授权。 |

普通函数和沙箱工具也可以通过[独立适配器](subsystems/tool-adapter.md#独立调用)执行。沙箱调用方提供目标会话和逐项凭证，无须创建 Worker 或运行模型循环。[沙箱工具](subsystems/tool-usage.md#声明沙箱工具)在函数体内选择实际操作。框架绑定本次入口，沙箱按操作鉴权，不依赖上层工具名。

## 从启动到回收

1. [启动宿主](development.md#启动项目)时先装配共享能力，再打开沙箱状态目录并启动 Router。调用方按需创建 Worker。打开 Worker 本身不会发起模型请求。
2. 调用方新建或恢复会话，发起回合。每次请求前，循环按 Worker 可用范围和本步选择取得[工具快照](subsystems/tool-adapter.md#快照与调用资格)，把工具定义和请求上下文交给模型。
3. 模型返回工具调用时，宿主按原快照调用工具校验入口并准备批次。Worker 逐项复核调用资格，[ToolAdapter](subsystems/tool-adapter.md) 转发业务调用、内部凭证和结果。工具可见性不能代替后端授权。[后台作业调度](subsystems/background-jobs.md)在等待作业或审批时让出执行名额，其他 Worker 可以继续运行。
4. 循环按调用顺序写入整批回执，再通知观察者。请求送达和历史写入分别确认。中断后，[恢复流程](subsystems/worker.md#补齐缺失的工具回执)按已有证据补齐结果，无法核实的外部操作需要单独查证。
5. [回收单个 Worker](subsystems/host.md#使用与关闭)会释放它的私有资源和宿主管理的对应绑定。关闭整个宿主时先停止新工作，等待 Worker 收尾，再保存可恢复的沙箱绑定并释放公共能力。重启后由调用方重建 Worker、恢复配置并核对会话归属。

## 扩展入口

- 新增公共能力时查[内置工具、Skill 与插件目录](subsystems/skills-and-plugins.md)。只向某个 Worker 提供函数、扩展说明或批次前置处理器时查[工具使用说明](subsystems/tool-usage.md)。
- 接入第三方工具时按[服务配置](subsystems/mcp-client.md#给业务设置页的接口)限制端点和工具范围。接入本机文件及命令时先建立[工作区绑定](subsystems/windows-sandbox.md#建立绑定)。
- 更换模型协议或调整上下文处理时查[模型、上下文与诊断](subsystems/worker.md#模型上下文与诊断)。验证范围见[隔离回归](development.md#隔离回归)。
