# 能力管理与 Worker 授权架构

## 当前能力管理层

工具、Skill、插件和 MCP 客户端集中在 [harness/capabilities/](../src/agent_org/harness/capabilities/)。
宿主创建一个 [CapabilityManager](../src/agent_org/harness/capabilities/manager.py)，
通过 `host.tools` 取得共享的 `ToolAdapter`。只有 [Host](../src/agent_org/host/application.py) 创建和回收 Worker 运行时。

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
    # 仅报价能看到 tax，纪要保留默认截图工具。
    assert quote.get_skill_descriptions() == [{"id": "tax", "description": "报价流程"}]
    assert "view_image" in host.tools.snapshot(state=notes).schemas()
```

`quote` 和 `notes` 都是 [WorkerRuntime](../src/agent_org/harness/runtime.py) 实例。
它们保存各自的工具作用域、Skill 状态、插件开关、MCP 连接和沙箱绑定。
`open_worker` 只准备运行状态。真正执行任务时，宿主把状态、适配器和模型交给
[`ConversationSession.run`](Worker运行与恢复.md#开始和继续一段对话)，由 `AgentLoop` 驱动回合。
需要连接第三方服务时，宿主调用 [`host.capabilities.open_mcp(quote)`](MCP客户端接入方案.md)。

当前 `skills` 参数登记传入的 Skill，`plugins` 参数沿用[已有插件开关](工具使用说明.md#插件开关与作用域)。
下面的三张权限表、`CapabilityAccess` 和模型侧的 `plugin` 启动工具仍属于目标设计。

## 目标架构与组件分工

```text
应用宿主 Host
├── Router                             协调助手，当前仅接入启动和停止
├── SandboxManager                     统一管理工作区绑定与恢复
├── CapabilityManager                  共享的能力管理入口
│   ├── SkillManager                   索引 Skill、读取正文和资源
│   ├── PluginManager                  解析插件清单、按需装配插件
│   ├── MCP 客户端                     按 Worker 管理服务连接和远端工具
│   └── ToolAdapter                    发布工具快照、路由调用和转交结果
│       └── 具体工具                   校验自身参数、生成纠错提示、执行业务操作
│
└── Worker                             每个 Worker 独立运行
    ├── WorkerRuntime                  管理私有工具的注册、撤销与替换
    │   ├── permissions                宿主授予的权限
    │   ├── CapabilityAccess           过滤目录、核对访问请求
    │   ├── active_plugins             已启动的插件
    │   └── ToolScope                  当前工具、绑定与调用快照
    └── AgentLoop                      调用模型、组织工具调用、反馈错误并统计纠错次数
```

### Worker 目录

[worker/roles/](../src/agent_org/worker/roles/) 预留给角色定义，
[worker/permissions/](../src/agent_org/worker/permissions/) 预留给权限配置、授权规则和
`CapabilityAccess`。按此设计，宿主创建 Worker 时向 `WorkerRuntime` 注入访问检查接口。
工具实现沿用[内置工具和插件的存放约定](Skill目录与工具存放约定.md#脚本与工具的存放位置)。

### 宿主看到的目录

`CapabilityManager` 按[目录约定](Skill目录与工具存放约定.md#目标目录结构)建立公共索引。
宿主创建 Worker 时可以查询以下四类信息。每项都有稳定 ID、名称和简介。

| 类别 | 归属信息 | 示例 |
| --- | --- | --- |
| 内置工具 | 功能分组 | `powershell` 属于 `shell`，执行时使用沙箱 |
| 外部工具 | 来源类型及所属插件 ID 或 MCP 服务 ID | `read_excel` 来自插件 `office` |
| Skill | 独立 Skill 或所属插件 ID | `office/excel-analysis` 属于 `office` |
| 插件 | 所含 Skill 和工具的 ID | `office` 提供表格分析流程和读写工具 |

索引插件清单时只记录入口，启动时才装配工具。MCP 工具按对应服务连接和账户查询，
连接、凭证和实际授权留在所属 Worker。

## 宿主授权与 Worker 检查

宿主在创建 Worker 时传入三张权限表，运行期间也可以更新。以下是报价 Worker 的示例配置。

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
- 插件内的 Skill 和工具要求所属插件与子项同时获准。启动插件只改变运行状态，不修改权限表。
- 列目录、按 ID 访问和执行前复核都使用当前 Worker 的同一份授权。宿主撤权后，
  旧快照和重启前的激活记录都不能恢复调用资格。

## AgentLoop 如何发现和调用能力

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
启动 Office 后，下一次请求新增 `read_excel`，始终不发布 `write_excel`。
同一宿主下未获 Office 授权的会议纪要 Worker 看不到 Office 及其子项。

## 拒绝访问与执行错误

**Worker 决定是否准入，具体组件处理准入后的错误。** 模型猜中未授权 ID 时，
Worker 在读取正文、装配插件或执行工具前拦截。对模型而言，未授权与实际不存在返回相同的结果。

| 情况 | 返回给模型 | 内部处理 |
| --- | --- | --- |
| 目标未获授权或不存在 | 按目标返回“Skill 不存在”“插件不存在”或“工具不存在” | 宿主日志区分授权拒绝和查无此项 |
| 已授权的 Skill 文件损坏或插件初始化失败 | 读取失败或启动失败 | 对应管理组件处理，启动失败时撤销本次装配 |
| 已发布工具的参数错误 | 错误字段、原因和修正示例 | 具体工具生成纠错提示，AgentLoop 按原调用 ID 反馈并计数，该项不进入业务执行 |
| 已授权工具的具体操作被拒绝 | 操作被拒绝或需要审批 | 沙箱或外部服务执行各自的权限规则 |

不同工具的纠错示例与现有代码的差异见[工具调用校验与路由职责迁移](工具调用校验与路由职责迁移.md)。
目录过滤只能控制后续发现和访问。宿主还需限制资源文件的可读范围，撤权也无法收回已交付的正文。
