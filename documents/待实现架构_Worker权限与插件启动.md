# 待实现架构｜Worker 权限与插件启动

目标是让宿主分别授权工具、Skill 和插件。模型可以先读获准的 Skill，需要工具时再启动插件。
**当前版本使用 Worker 作用域和插件开关，尚未实现默认拒绝的权限字典或模型侧 `plugin` 工具。**

## 当前实现对照

以下按 `97f3b91` 的源码和隔离测试核对。
[Host](../src/agent_org/host/application.py) 负责创建和回收进程内的 Worker。
它启动 [CapabilityManager](../src/agent_org/harness/capabilities/manager.py)、
可选的沙箱管理器和 Router，通过 `host.tools` 共享工具适配器。
`open_worker()` 只准备 [WorkerRuntime](../src/agent_org/harness/runtime.py)。
执行回合时，调用方把运行状态、适配器和模型交给
[`ConversationSession.run()`](../src/agent_org/harness/session.py)。

### 现有开关如何生效

下面的例子沿用[能力隔离测试](../tests/test_capability_manager.py)。
宿主只给报价 Worker 登记 `tax` 并关闭查看截图的入口。纪要 Worker 保留默认开关。

```python
from agent_org.host import Host
from agent_org.harness.capabilities.tools import SkillSpec

with Host(sandbox_directory=None) as host:
    quote = host.open_worker(
        "报价",
        skills=[SkillSpec("tax", "报价流程", "先确认税费口径。")],
        plugins={"builtin.view_image": False},
    )
    notes = host.open_worker("纪要")
    assert ("tax", "报价流程") in host.tools.snapshot(state=quote).catalog
    assert "view_image" not in host.tools.snapshot(state=quote).schemas()
    host.close_worker(quote)
    assert "view_image" in host.tools.snapshot(state=notes).schemas()
```

`skills` 接收要登记的 `SkillSpec` 序列，公共 Skill 仍可见。
`plugins` 和 `configure_plugins()` 按插件 ID 配置开关。后者替换整张开关表。
省略的项沿用兼容的逐工具设置，未配置时默认启用。显式插件开关优先，同组工具不能拆开选择。
工具能否使用还取决于 Worker 的工具范围、沙箱绑定和具体操作权限。
见 [PluginBindings](../src/agent_org/harness/capabilities/plugins/manager.py)
和[开关默认值](../src/agent_org/harness/capabilities/tools/catalog.py)。

- 在目录测试中，关闭 `office` 会隐藏该插件的 `office/quote`，按名称猜测也读不到正文。
  独立的 `quote` 仍可用。
- 关闭 `builtin.skills` 只撤下模型的 `skill` 入口。宿主仍可预加载可用的 Skill。
  `get_skill_descriptions()` 供运行时生成目录，模型没有列表查询工具。
- `restrict_tools()` 收紧 Worker 的工具范围。`host.tools.snapshot(state=quote, selection=["skill"])`
  只筛选本步工具。
  两者都没有为每个 Skill 和插件建立独立的授权记录。

### 从目录到工具调用

| 环节 | 当前实现 | 隔离测试 |
| --- | --- | --- |
| 默认扫描 | [ToolCatalog](../src/agent_org/harness/capabilities/tools/loading.py) 索引 Harness 内的独立 Skill、插件清单及其 Skill。插件技能按 `插件 ID/技能名` 发布。扫描不导入插件 Python 工具，也不向模型提供可启动的插件目录 | [目录与插件禁用](../tests/test_skill_catalog.py) |
| 读取 Skill | [SkillManager](../src/agent_org/harness/capabilities/skills/manager.py) 属于单个 Worker。模型调用 `skill` 只传 `name`。文件型结果包含真实路径、基础目录、相对资源指引和正文，内存型只返回正文。带配套工具的 `SkillSpec` 或旧目录 Skill 可在读取时注册工具 | [精确名称、配套工具和恢复](../tests/test_skill_delivery.py) |
| 装配工具 | 宿主可显式通过 [ToolPluginSession](../src/agent_org/harness/capabilities/tools/plugins.py) 挂载并接入可信插件。Worker 用 `register_tools()` 注册私有工具，调用返回的函数撤销。模型无法自行启动插件 | [插件挂载、撤销与工具范围](../tests/test_tool_scope.py) |
| MCP | 宿主通过 `host.capabilities.open_mcp(worker)` 为指定 Worker 创建[客户端](../src/agent_org/harness/capabilities/mcp/client.py)。客户端按服务配置筛选远端工具，经 Worker 的 `replace_tool_set()` 更新 | [服务配置、刷新与隔离](../tests/test_mcp_client.py) |
| 发布与执行 | [AgentLoop](../src/agent_org/harness/agent_loop/loop.py) 每步取得工具快照。[ToolAdapter](../src/agent_org/harness/capabilities/tools/adapter.py) 在批次钩子前统一发起参数校验，[调度器](../src/agent_org/harness/capabilities/tools/dispatcher.py) 在执行前复核步骤、绑定和当前工具实现。AgentLoop 按调用 ID 反馈并统计格式错误 | [旧快照与撤销](../tests/test_shared_tools.py)、[参数纠错](../tests/test_tool_scope.py) |

当前拒绝结果也有区别。例如未配置 `runtime_services` 时，读取被禁用的 Skill 可返回
`SKILL_DISABLED`，未知名称则提示技能不存在。已撤销的工具可返回 `TOOL_REVOKED`。
现有测试确认禁用的插件 Skill 不泄露文件路径，尚未覆盖下文要求的统一返回结果。

## 待实现设计

### 组件分工与宿主目录

Host 继续独占 Worker 生命周期，在创建 Worker 时注入权限和访问检查接口。
[worker/roles/](../src/agent_org/worker/roles/) 和
[worker/permissions/](../src/agent_org/worker/permissions/) 目前均为预留目录。
后者计划存放权限配置、授权规则和 `CapabilityAccess`。

| 组件 | 目标职责 |
| --- | --- |
| `CapabilityManager` | 为宿主提供公共索引，协调 Skill 读取、插件装配、MCP 和共享工具适配器 |
| `SkillManager`、`PluginManager` | 前者读取 Skill 正文和资源位置，后者解析清单、按需装配插件 |
| `WorkerRuntime` | 保存本 Worker 的权限和已启动插件，管理私有工具的注册、撤销与替换 |
| `ToolScope` | 维护作用域内的工具、绑定和快照 |
| `CapabilityAccess` | 按同一份授权过滤目录、检查指定 ID、复核执行资格 |
| `ToolAdapter`、具体工具、`AgentLoop` | 适配器发布快照和路由调用，各工具校验参数并生成纠错提示，回合循环反馈结果并统计纠错次数 |

公共索引沿用[目录约定](subsystems/skills-and-plugins.md)。宿主需要查询以下四类信息，
每项都有稳定 ID、名称和简介。

| 类别 | 归属信息 | 示例 |
| --- | --- | --- |
| 内置工具 | 功能分组 | `powershell` 属于 `shell`，执行时使用沙箱 |
| 外部工具 | 来源类型及所属插件 ID 或 MCP 服务 ID | `read_excel` 来自插件 `office` |
| Skill | 独立 Skill 或所属插件 ID | `office/excel-analysis` 属于 `office` |
| 插件 | 所含 Skill 和工具的 ID | `office` 提供表格分析流程和读写工具 |

索引插件清单时只记录入口，启动时才装配工具。MCP 工具按对应服务连接和账户查询，
连接、凭证和实际授权留在所属 Worker。

### 宿主授权与 Worker 检查

宿主在创建 Worker 时传入 `permissions` 字典，运行期间也可以更新。
以下是报价 Worker 的目标配置。示例 ID 用于说明授权关系，当前 `open_worker()` 不接受这份配置。

```json
{
  "tools": {
    "builtin.skill": true,
    "builtin.plugin": true,
    "office.read_excel": true,
    "office.write_excel": false
  },
  "skills": {
    "office/excel-analysis": true
  },
  "plugins": {
    "office": true,
    "browser": false
  }
}
```

- 只有显式为 `true` 的项才允许发现和访问。`false` 和缺少该 ID 都表示拒绝。
- 插件内的 Skill 和工具要求所属插件与子项同时获准。父项拒绝时，子项即使为 `true` 也不能使用。
  启动插件时用本 Worker 的 `active_plugins` 记录启动状态，不修改权限表。
- 列目录、按 ID 访问和执行前复核都使用当前 Worker 的同一份授权。宿主撤权后，
  旧快照和重启前的激活记录都不能恢复调用资格。

### 模型发现和调用能力

每次模型请求前，`CapabilityAccess` 从共享索引选出本 Worker 获准的条目，
结合插件状态和工具作用域生成快照。`AgentLoop`、`skill` 和 `plugin` 都通过这个入口访问能力。
系统提示词列出完整的已授权 Skill 和插件目录，包括尚未启动的插件及其状态。
插件详情也只列获准的子项。API 的 `tools` 字段只发布本步可调用工具的 Schema。

| 模型操作 | Worker 与管理组件的处理 |
| --- | --- |
| 用 `skill` 按名称读取 | 模型只传 `name`。Worker 核对权限后，由 `SkillManager` 通过原工具消息返回正文及可用的资源位置。读取不启动插件，也不注册工具 |
| 用 `plugin` 启动已有插件 | Worker 核对权限，`PluginManager` 装配插件，`WorkerRuntime` 将获准工具注册到自己的作用域，下一次请求生效 |
| 调用具体工具 | 目标工具按本步定义校验自己的参数。通过后由适配器路由，执行前由 Worker 复核授权。沙箱和外部服务检查具体操作权限 |

以上述报价 Worker 为例，模型从第一轮就能看到 Office 并读取表格分析流程。
启动前不能调用 `read_excel`。启动成功后的下一次请求新增 `read_excel`，始终不发布 `write_excel`。
同一宿主下未获 Office 授权的会议纪要 Worker 看不到 Office 及其子项。

### 拒绝访问与执行错误

**Worker 决定是否准入，具体组件处理准入后的错误。** 模型猜中未授权 ID 时，
Worker 在读取正文、装配插件或执行工具前拦截。对模型而言，未授权与实际不存在返回相同的结果。

| 情况 | 返回给模型 | 内部处理 |
| --- | --- | --- |
| 目标未获授权或不存在 | 按目标返回“Skill 不存在”“插件不存在”或“工具不存在” | 宿主日志区分授权拒绝和查无此项 |
| 已授权的 Skill 文件损坏或插件初始化失败 | 读取失败或启动失败 | 对应管理组件处理，启动失败时撤销本次装配 |
| 已发布工具的参数错误 | 错误字段、原因和修正示例 | 具体工具生成纠错提示，AgentLoop 按原调用 ID 反馈并计数，该项不进入业务执行 |
| 已授权工具的具体操作被拒绝 | 操作被拒绝或需要审批 | 沙箱或外部服务执行各自的权限规则 |

不同工具的纠错示例与现有代码的差异见[工具参数校验与纠错](待实现架构_工具参数校验与纠错.md)。
目录过滤只能控制后续发现和访问。宿主还需限制资源文件的可读范围，撤权也无法收回已交付的正文。
