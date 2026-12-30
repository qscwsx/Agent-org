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

[宿主](../../../../src/agent_org/host/application.py)直接持有工具调用入口，通过 `host.open_mcp(state)` 创建私有连接。[技能工具](../../../../src/agent_org/harness/capabilities/tools/builtin/common/skill.py)只生成读取请求，具体作用域在上层选择。保留上层只读访问公共定义的路径，避免把每个组件操作都转为协调器上的转发方法。显式工厂会话位于 [plugin_session.py](../../../../src/agent_org/harness/plugin_session.py)，旧接口的私有配套字段仅用于兼容。

[目录插件](../../../../documents/subsystems/skills-and-plugins.md#目录插件与工具绑定)在启动时由显式工厂装配。授权参数省略时沿用原有范围。公共插件卸载后重启宿主才会重新发现，带工具绑定的技能在恢复历史时需要重新读取。

## 验证

[全包检查](../../../../tests/check_capabilities.py)覆盖依赖方向、方法数量、语句数量、分支数量和协调器调用范围。静态规则不能穷举运行时动态访问，需配合[新进程导入与反例](../../../../tests/test_capability_boundaries.py)及人工审查。[临时 Office 插件](../../../../tests/test_capability_packages.py)验证装配回滚、并发卸载、按步绑定、同名重挂和权限隔离。[旧工厂测试](../../../../tests/test_tool_scope.py)验证拒绝停用后可以重试。

本轮运行 176 项隔离测试全部通过。[固定报价回放](../../../../tests/test_sandbox_harness.py)完成 4 个动作，首次参数合法 3 次，纠错 1 次，重复启动 0 次。6 次模拟请求共 47,027 字节，其中上下文 7,655 字节，单次回放耗时约 0.54 秒。回放不代表真实模型性能。
