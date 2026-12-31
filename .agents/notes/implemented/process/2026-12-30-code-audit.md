# Agent Note: 编码后的死代码与架构依赖审计 Skill

Status: implemented

## 问题与决定

删除一处调用可能使其他模块的一整组函数失去入口。组内互相调用，甚至仍会访问公共函数。仅检查名称出现次数、模块导入或本轮修改的文件，都会漏掉这些情况。

按[项目指南](../../../../AGENTS.md)在每轮修改 Python 代码后、提交前调用仓库自带的 [code-audit](../../../skills/code-audit/SKILL.md)。报告用于复核，不自动删除或修改候选。手工提交不会触发 Git 钩子。已提供 JSON、可选失败退出码及基线对比，是否设置远端 CI 阻断留待试用。用法和报告字段见[开发与验收](../../../../documents/development.md#代码审计)。

## 实现与取舍

- [范围选择](../../../skills/code-audit/scripts/sources.py)区分读取范围与报告范围。严格局部检查不读取包外源码，保留外部未知的结论。跨包核对可以查询其他模块，但不报告其他模块的问题。排除测试文件时，文件名过滤同时作用于工作区和 Git 快照。
- [符号分析](../../../skills/code-audit/scripts/symbols_graph.py)分开计算生产和测试路径。按显式继承、方法重写及协议成员关联候选实现。类型信息不足时保留疑点。入口、兼容导出、装饰器、清单及回调按实际作用建边。豁免只影响报告。
- [审计规则](../../../skills/code-audit/scripts/diagnostics.py)先沿有向关系计算可达集，再把剩余节点按弱连通分量分组。两个孤岛即使调用同一个可达函数，也不会因此合并。模块循环按强连通分量单独报告。越层和同级访问复用[能力层检查](../../../../tests/check_capabilities.py)，把装配点检查拆成接收快照文本的函数，避免历史检查读取当前业务源码。
- [审计入口](../../../skills/code-audit/scripts/audit.py)对比两份完整分析结果，换取对未修改文件的覆盖。代价是增量报告仍需读取完整分析范围。暂不缓存。Ruff 和 Vulture 补充单项证据，不能单独决定删除。
- [离线调用图](../../../skills/code-audit/scripts/visual.py)按选定符号展示直接上下游和可能的分派，可以搜索、切换节点、查看同组符号和显示测试调用。图中隐藏测试调用只影响显示。排除测试文件会重新计算可达性。

## 首版验证

在提案修订 `9dccd6f` 基础上验证首版。测试只使用隔离源码、临时 Git 仓库和仓库历史，没有调用真实模型或执行被审计的业务逻辑。

| 验证 | 观察结果 |
| --- | --- |
| [图分析样本](../../../skills/code-audit/tests/test_graph.py)和[命令行样本](../../../skills/code-audit/tests/test_command.py) | 共 24 项通过。入口 A → B → C，另有 D → C、D → E、F → C 时，只有 D 和 E 同组。删除最后一个调用方的样本中，增量与前后全量差集一致，遗漏 0 项。 |
| 分派与注册 | 显式实现可达时保留接口约束。具体基类调用不会启用闲置重写。覆盖 ABC、Protocol、同名无关方法、回调、动态导入、清单、访问器和嵌套模型字段。 |
| 历史对照 | `8eca610` 中 `execution_operation` 和 `is_execution_tool` 两个候选均检出且同组，`WSL_OPERATION_SCHEMAS` 保持可达。[移除旧契约](../simplification/2026-12-30-remove-wsl-contract.md)的 `8f8389f` 不再报告该组。 |
| 源码抽查 | `env_optional_int`、`env_optional_seconds`、`call_purpose`、`directory_plugins` 四个候选在生产和测试源码中均未找到外部显式引用。`Host.open_worker`、`ConversationSession.run`、`MCPServices.statuses`、`AgentLoop.run` 均可达。[流策略](../../../../src/agent_org/harness/model/stream_policy.py)的四个跨模块导入均列出实际访问证据。 |
| 全量与过滤对照 | 本机一次完整分析和出图读取 153 个文件，约 1.63 秒。排除 `test*.py` 后读取 131 个文件，约 1.42 秒。新增的 70 个疑似不可达符号正好是原先仅测试可达的集合。 |
| 界面与边界 | 在离线浏览器核对两份图、搜索、上下游跳转、返回、分页、孤岛和测试调用筛选。能力层静态检查与 [13 项边界回归](../../../../tests/test_capability_boundaries.py)通过。 |

固定样本和定向抽查无法估计全仓真实误报率。未知反射、复杂多重继承、工厂返回类型和仓库外调用仍需人工复核。扫描耗时只反映本次环境，不能作为 CI 性能门槛。
