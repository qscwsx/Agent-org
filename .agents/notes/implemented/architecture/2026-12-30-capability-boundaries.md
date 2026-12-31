# Agent Note: 能力层的依赖方向、共享实例和插件装配

Status: implemented

## 问题与替代范围

[旧管理器提案](../../proposed/architecture/2026-12-21-skill-and-plugin-managers.md)规定了局部职责，但未覆盖所有同级组件和反向调用。它也没有约束适配器临时创建注册表、协调类积累业务代码等情况。本议题接替其实施范围，保留[按 Skill 绑定发布插件工具](../../proposed/architecture/2026-12-22-plugin-tools-via-skills.md)的规则。拒绝反馈仍见[权限议题](../../proposed/architecture/2026-12-14-worker-access-and-plugin-startup.md)。

## 设计决定

遵守[总体架构](../../../../documents/architecture.md#能力层必须遵循的原则)。每个 Host 创建一个能力域。域内只有一套 CapabilityManager、PluginManager、SkillManager 和公共 ToolRegistry。它们随宿主回收，不跨宿主复用。Worker 的私有视图、连接、已读状态和每步快照各自独立。

- CapabilityManager 安排发现、登记、发布和逆序清理，传递完整 ID、贡献、资源与撤销句柄。组件通过数据交接，不持有对方，也不能回调调用方的具体运行时。共享数据契约和无状态函数可以复用。
- PluginManager 校验清单、插件归属和工具绑定，管理可信实现与资源。SkillManager 索引独立和插件内的 Skill，按名复核路径并读取内容。ToolRegistry 独占公共工具定义。ToolAdapter 只处理传入的定义、Schema、校验和调用。独立适配器不构造临时注册表。
- Host 持有 WorkerTools，负责 MCP 会话和实例归属。Worker 维护权限、私有登记、执行包装和工具版本。ToolScope 只读公共定义。公共登记身份与局部权限版本分别复核，撤销和同名重挂不能复用旧调用资格。
- 按旧提案的 Office 示例，插件使用 plugin.yaml 绑定已发现的 Skill 和本插件提供的工具名。发现不执行脚本。独立 Skill、插件和内置工具分别限制。读取成功后才向下一步提供有效绑定的并集，查询、无绑定、读取失败和按工具名猜测均不能扩大集合。实际操作仍由后端授权。

## 迁移与取舍

保留显式目录、旧 JSON 和内存 Skill 的兼容路径。新清单拒绝重复或越权绑定。公共装配失败须释放本次资源，停用检查失败保留可重试状态。在途调用受保护，新的同名实例不继承权限。

[宿主](../../../../src/agent_org/host/application.py)直接持有工具调用入口，通过 `host.open_mcp(state)` 创建私有连接。[技能工具](../../../../src/agent_org/harness/capabilities/tools/builtin/common/skill.py)只生成读取请求，具体作用域在上层选择。保留上层只读访问公共定义的路径，避免把每个组件操作都转为协调器上的转发方法。插件登记统一经过 [PluginManager](../../../../src/agent_org/harness/capabilities/plugins/manager.py)，Worker 只维护本地选择、私有工具与必要的停用检查。

[目录插件](../../../../documents/subsystems/skills-and-plugins.md#目录插件与工具绑定)在启动时由显式工厂装配。授权参数省略时沿用原有范围。公共插件卸载后重启宿主才会重新发现，带工具绑定的技能在恢复历史时需要重新读取。

### 间接依赖与会话接入

只查显式导入会漏掉默认包入口、闭包和绑定方法。单独导入 [ToolAdapter](../../../../src/agent_org/harness/capabilities/tools/adapter.py) 时按需解析包入口。[Worker 调度](../../../../src/agent_org/harness/worker_dispatch.py)持有会话相关的批次、扩展执行和取消回调。适配器只返回工具结果或请求数据。MCP 定义中的服务 ID 与登记标识不持有连接对象，由上层发送前核对当前登记。显式目录按清单加载工具，不向插件传递 Worker 身份。

沙箱挂载标记只用于复核当前代次，撤销句柄由运行时保管。后端通过取消和唤醒事件中断正在运行的回合。为保留阻塞流的主动取消能力，[上层生命周期](../../../../src/agent_org/harness/agent_loop/lifecycle.py)在活动沙箱回合中使用一个等待线程并在退出前回收。技能和插件状态使用[共同的授权数据](../../../../src/agent_org/harness/plugin_access.py)，由 Worker 在开关提交后清理失效技能。

### 取消旧插件装配入口

`edfdd7a` 将旧初始化回调的参数缩小到只读身份，但保留了执行回调的路径。独立的 `ToolPluginRegistry` 与 `ToolPluginSession` 也可以绕过公共目录，为单个 Worker 装配另一套插件。两条路径均已移除，包括 `bind_tool_adapter` 初始化、旧工厂登记、入口点发现、按会话挂载与 Worker 私有插件登记。

目录插件使用[宿主工厂和清单绑定](../../../../documents/subsystems/skills-and-plugins.md#目录插件与工具绑定)。工厂提供工具、资源清理和停用检查，Skill 由目录提供。外部插件若依赖旧工厂的配置、版本匹配或服务注入，迁移时须由接入方明确处理这些要求。显式目录中有停用检查的常驻工具仍隔离各会话的模块状态，公共成员只登记一次。

## 验证

[全包检查](../../../../tests/check_capabilities.py)覆盖依赖方向、方法数量、语句数量、分支数量和协调器调用范围。静态规则不能穷举运行时动态访问，需配合[新进程导入与反例](../../../../tests/test_capability_boundaries.py)及人工审查。[临时 Office 插件](../../../../tests/test_capability_packages.py)验证装配回滚、并发卸载、按步绑定、同名重挂和权限隔离。[本地停用检查](../../../../tests/test_tool_scope.py)验证拒绝后可重试且其他会话不受影响。[边界测试](../../../../tests/test_capability_boundaries.py)检查旧工厂接口已移除，常驻与按需加载均不会执行旧身份回调。

初次实施时 176 项隔离测试全部通过。[固定报价回放](../../../../tests/test_sandbox_harness.py)完成 4 个动作，首次参数合法 3 次，纠错 1 次，重复启动 0 次。6 次模拟请求共 47,027 字节，其中上下文 7,655 字节，单次回放耗时约 0.54 秒。回放不代表真实模型性能。

补充间接引用检查后，全量回归通过 181 项。[边界测试](../../../../tests/test_capability_boundaries.py)逐个冷启动管理组件和适配器，验证闭包、偏函数和绑定方法的反例，以及当时旧插件得到的字段。[MCP 测试](../../../../tests/test_mcp_client.py)检查实际快照中的远端定义，[模拟沙箱](../../../../tests/test_sandbox_harness.py)在活动回合中复核批次入口与中断信号。对象检查覆盖被测实例持有的数据，不遍历解释器栈、模块全局变量或任意第三方代码。
