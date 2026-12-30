# Agent Note: Worker 权限与插件启动

Status: proposed

## 问题

宿主如何让报价 Worker 查看获准的插件和 Skill，在撤权后拒绝旧调用，并保证同一宿主下的其他 Worker 只能使用各自获准的能力？

插件启动工具最早见于 `7845079`（2026-12-14），`5944fd7` 补充 Worker 授权和共享目录的分工。前一稿让插件启动后才显示技能，后一稿将读取说明与启动工具分开。后续的[管理器架构提案](2026-12-21-skill-and-plugin-managers.md)明确了插件白名单、Skill 独立读取与 YAML 工具绑定。本记录保留访问检查和错误反馈的讨论，早期的接口示例仅供追溯。

## 交付范围与缺口

[能力层边界与装配](../../implemented/architecture/2026-12-30-capability-boundaries.md)已实现三类可选白名单、目录插件绑定和显式读取。当前接口见[目录插件与工具绑定](../../../../documents/subsystems/skills-and-plugins.md#目录插件与工具绑定)。下列差异对应早期方案，统一拒绝反馈仍待讨论。

目标架构在[Worker 白名单与模型可见范围](2026-12-21-skill-and-plugin-managers.md#worker-白名单与模型可见范围)中定义三类授权。[插件工具只随 Skill 绑定注入](2026-12-22-plugin-tools-via-skills.md)。下文由模型启动插件、逐项授权和单独设置 `CapabilityAccess` 的方案仅供追溯。

- [宿主](../../../../documents/subsystems/host.md)已管理进程内的 Worker 和共享能力。[插件开关和作用域](../../../../documents/subsystems/tool-usage.md#插件开关与作用域)支持按 Worker 过滤工具。缺省的开关可启用成员，`restrict_tools()` 只收紧工具名的范围，`selection` 只影响本步。尚无默认拒绝的三张权限表或 `CapabilityAccess`。
- [目录扫描](../../../../documents/subsystems/skills-and-plugins.md#加载方式)索引插件及 Skill，宿主可显式装配可信工厂。读取带配套工具的内存或旧版 Skill 可以激活工具。模型没有 `plugin` 入口，默认目录不按需装配插件 Python 工具。
- [Skill 隔离测试](../../../../tests/test_skill_catalog.py)检查禁用插件的技能不可读、独立技能仍可用且拒绝结果不泄露路径。未提供 `runtime_services` 时，禁用项可报 `SKILL_DISABLED`，未知名称的反馈不同。工具撤销还可报 `TOOL_REVOKED`。下文统一拒绝反馈仍待实现。

## 早期备选方案

本节记录最初的职责划分和配置示例。它把插件选择和工具装配合并为一次启动操作，要求宿主重复列出每个获准成员。当前设计允许插件内多个 Skill 独立加载，工具定义由宿主共享，具体分工见[组件职责](2026-12-21-skill-and-plugin-managers.md#组件职责)。

### 组件分工与宿主目录

Host 继续独占 Worker 生命周期，在创建 Worker 时注入权限和访问检查接口。[worker/roles/](../../../../src/agent_org/worker/roles/) 和[worker/permissions/](../../../../src/agent_org/worker/permissions/) 目前均为预留目录。后者计划存放权限配置、授权规则和 `CapabilityAccess`。

| 组件 | 目标职责 |
| --- | --- |
| `CapabilityManager` | 为宿主提供公共索引，协调 Skill 读取、插件装配、MCP 和共享工具适配器 |
| `SkillManager`、`PluginManager` | 前者读取 Skill 正文和资源位置，后者解析清单、按需装配插件 |
| `WorkerRuntime` | 保存本 Worker 的权限和已启动插件，管理私有工具的注册、撤销与替换 |
| `ToolScope` | 维护作用域内的工具、绑定和快照 |
| `CapabilityAccess` | 按同一份授权过滤目录、检查指定 ID、复核执行资格 |
| `ToolAdapter`、具体工具、`AgentLoop` | 适配器发布快照和路由调用，各工具校验参数并生成纠错提示，回合循环反馈结果并统计纠错次数 |

公共索引沿用[目录约定](../../../../documents/subsystems/skills-and-plugins.md)。宿主需要查询以下四类信息，每项都有稳定 ID、名称和简介。

| 类别 | 归属信息 | 示例 |
| --- | --- | --- |
| 内置工具 | 功能分组 | `powershell` 属于 `shell`，执行时使用沙箱 |
| 外部工具 | 来源类型及所属插件 ID 或 MCP 服务 ID | `read_excel` 来自插件 `office` |
| Skill | 独立 Skill 或所属插件 ID | `office/excel-analysis` 属于 `office` |
| 插件 | 所含 Skill 和工具的 ID | `office` 提供表格分析流程和读写工具 |

索引插件清单时只记录入口，启动时才装配工具。MCP 工具按对应服务连接和账户查询，连接、凭证和实际授权留在所属 Worker。

### 宿主授权与 Worker 检查

宿主在创建 Worker 时传入 `permissions` 字典，运行期间也可以更新。以下是早期方案用来说明逐项授权的配置示例。当前 `open_worker()` 不接受这份配置。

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
- 插件内的 Skill 和工具要求所属插件与子项同时获准。父项拒绝时，子项即使为 `true` 也不能使用。启动插件时用本 Worker 的 `active_plugins` 记录启动状态，不修改权限表。
- 列目录、按 ID 访问和执行前复核都使用当前 Worker 的同一份授权。宿主撤权后，旧快照和重启前的激活记录都不能恢复调用资格。

### 早期模型调用流程

每次模型请求前，`CapabilityAccess` 从共享索引选出本 Worker 获准的条目，结合插件状态和工具作用域生成快照。`AgentLoop`、`skill` 和 `plugin` 都通过这个入口访问能力。系统提示词列出完整的已授权 Skill 和插件目录，包括尚未启动的插件及其状态。插件详情也只列获准的子项。API 的 `tools` 字段只发布本步可调用工具的 Schema。

| 模型操作 | Worker 与管理组件的处理 |
| --- | --- |
| 用 `skill` 按名称读取 | 模型只传 `name`。Worker 核对权限后，由 `SkillManager` 通过原工具消息返回正文及可用的资源位置。读取不启动插件，也不注册工具 |
| 用 `plugin` 启动已有插件 | Worker 核对权限，`PluginManager` 装配插件，`WorkerRuntime` 将获准工具注册到自己的作用域，下一次请求生效 |
| 调用具体工具 | 目标工具按本步定义校验自己的参数。通过后由适配器路由，执行前由 Worker 复核授权。沙箱和外部服务检查具体操作权限 |

以上述报价 Worker 为例，模型从第一轮就能看到 Office 并读取表格分析流程。启动前不能调用 `read_excel`。启动成功后的下一次请求新增 `read_excel`，始终不发布 `write_excel`。同一宿主下未获 Office 授权的会议纪要 Worker 看不到 Office 及其子项。

## 拒绝访问与执行错误

**建议由 Worker 决定是否准入，具体组件处理准入后的错误。** 模型猜中未授权 ID 时，Worker 在返回详情、读取正文或执行工具前拦截。建议对模型统一未授权与实际不存在的反馈。

| 情况 | 返回给模型 | 内部处理 |
| --- | --- | --- |
| 目标未获授权或不存在 | 按目标返回“Skill 不存在”“插件不存在”或“工具不存在” | 宿主日志区分授权拒绝和查无此项 |
| 已授权的 Skill 文件损坏 | 读取失败 | 保留原有状态，不注入本次请求对应的工具 |
| 已发布工具的参数错误 | 错误字段、原因和修正示例 | 具体工具生成纠错提示，AgentLoop 按原调用 ID 反馈并计数，该项不进入业务执行 |
| 已授权工具的具体操作被拒绝 | 操作被拒绝或需要审批 | 沙箱或外部服务执行各自的权限规则 |

不同工具的纠错示例与现有代码的差异见[工具参数校验与纠错](2026-12-16-tool-argument-validation.md)。

## 验收条件

1. 在同一宿主创建报价和纪要两个 Worker，仅报价获准使用 Office。按[同一插件在不同对话中的加载结果](2026-12-21-skill-and-plugin-managers.md#同一插件在不同对话中的加载结果)核对报价的目录、已读正文和下一步工具。纪要无法通过名称猜测获取插件、Skill、文件位置或工具。
2. 分别测试插件未列入白名单、运行中撤权和重启恢复。目录、直接访问和执行前复核应一致。旧快照、已读记录和重复加载均不得扩大权限。
3. 分别模拟未知 ID、未授权 ID 和读取损坏文件。前两者对模型的反馈一致，后者反馈实际故障。读取失败不能新增可调用工具，已发布的工具仍需通过后端操作授权。

## 风险与待讨论问题

撤权不能收回已交付的正文，资源文件仍需独立限制读取范围。若保留旧目录或内存 Skill 的自动激活能力，需要明确它们如何适用新授权。早期方案只考虑启动，未包含模型关闭、安装或创建插件的接口。
