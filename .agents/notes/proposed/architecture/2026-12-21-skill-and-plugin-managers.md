# Agent Note: SkillManager 与 PluginManager 的职责和 Worker 加载边界

Status: proposed

**未实现，已由[能力层边界与装配](../../implemented/architecture/2026-12-30-capability-boundaries.md)接替。** 本稿对上层接口隔离、所有同级组件的调用限制、实例唯一性和协调器规模的约束不够完善。保留原稿供追溯，以下设计和迁移观察对应当时的代码。

## 设计结论

Host 统一装配和卸载插件，登记共享的 Skill 与工具定义。**模型只能选择加载 Skill，Worker 根据 `plugin.yaml` 的绑定自动注入插件工具。** 一个插件工具在同一 Host 内只注册一次，多个 Skill 可以引用它。每个 Worker 独立维护本次对话的可见范围和已加载的 Skill。

以下是目标架构。当前实现仍读 [`plugin.json`](../../../../documents/subsystems/skills-and-plugins.md#插件目录)，尚未接入 YAML 清单。先做两个管理器及其装配边界，后续再接入按 Skill 绑定发布工具的流程。示例中的 Office 插件用于说明设计。

### 已确定的行为

- **公共工具定义只由 Host 持有。** Worker 通过只读引用访问公共注册表，只保存自身状态和私有工具，不持久保存公共工具定义或注册条目的副本。详见[公共工具的所有权与快照失效](#公共工具的所有权与快照失效)。
- Host 在创建 Worker 时分别限制独立 Skill、插件和内置工具。允许插件后，模型可以按需读取其中的任一 Skill。插件获准或完成全局装配都不会直接向模型发布插件工具。
- 查看插件和成员摘要不触发加载。模型不能按工具名要求装配、增减或替换工具，也不能通过启动整个插件绕过绑定。详见[插件工具的注入条件](2026-12-22-plugin-tools-via-skills.md)。
- 成功加载带绑定的 Skill 后，Worker 最早在下一次模型请求中发布其配套工具。没有绑定的 Skill 只交付说明，不改变已有工具集合。加载不会执行工具，也不会让同一插件下的其他 Skill 变为已读。
- SkillManager 负责读取。插件的绑定规则由 PluginManager 解析，由 Worker 应用。读取、重读和恢复都不向公共工具表注册或撤销函数。

本议题接替[Worker 权限与插件启动](2026-12-14-worker-access-and-plugin-startup.md)中有关插件成员授权、加载方式和组件分工的早期设想。该记录继续讨论拒绝访问、撤权和错误反馈。

## 组件职责

图中箭头表示调用方向。共享组件通过已有的数据结构交付定义，Worker 通过自己的作用域确定本步可用工具。

```mermaid
flowchart TD
    H[Host] --> C[CapabilityManager]
    H --> W[WorkerRuntime]
    C --> P[PluginManager]
    C --> S[SkillManager]
    C --> R[ToolRegistry]
    W -->|查询与读取| C
    W --> T[ToolScope]
    T -->|只读访问公共定义| R
    T -->|筛选本步工具| A[ToolAdapter]
```

| 组件 | 负责的操作与数据 | 约束 |
| --- | --- | --- |
| PluginManager | 发现插件，解析清单和绑定，管理插件的装载、停用、卸载与资源释放，提供插件状态和成员归属 | 交付插件声明和贡献内容，不调用 SkillManager 或 ToolAdapter，不保存对话状态 |
| SkillManager | 索引、登记、查询、撤销和按名读取独立及插件内的 Skill，定位资源 | 对两类 Skill 使用同一读取流程，不安装插件、不判断工具开关、不注册工具 |
| ToolRegistry | 由 Host 持有，维护公共工具定义及各自的注册身份，检查重名并返回撤销句柄 | 多个 Worker 和 Skill 共享同一份公共定义，只有 Host 可以变更公共注册表 |
| ToolAdapter | 根据工具定义提供 Schema，校验与转发调用，按调用 ID 返回结果 | 沿用[适配器边界](../../implemented/architecture/2026-12-16-tool-adapter-boundary.md)，不解析清单或判断 Skill 是否已读 |
| CapabilityManager | 协调装配顺序，关联各组件返回的 ID，保留公共注册的撤销句柄，协调失败回滚和卸载 | 只协调公共操作。清单解析、正文读取和工具校验分别由相应组件负责 |
| WorkerRuntime | 保存本实例的白名单、私有登记、已加载的 Skill 及会话绑定，根据有效的 Skill 绑定确定可注入的插件工具 | 读取成功后应用绑定。关闭只清理本 Worker，禁止用同名新 Worker 接管旧实例的状态 |
| ToolScope | 管理本 Worker 的私有工具、逐工具权限版本、本步快照和在途调用 | 按工具复核注册身份、权限版本和当前调用资格，维持[快照规则](../../../../documents/subsystems/tool-adapter.md#快照与调用资格) |

Host 继续负责[创建、核对和回收 Worker](../../../../documents/subsystems/host.md#启动顺序)。图中省略已有的 `WorkerTools` 调用入口。ToolScope 通过[本 Worker 的工具命名空间](../../../../src/agent_org/harness/capabilities/tools/registry.py)读取定义。新增普通插件工具、修改业务参数或调整绑定都不要求改变 ToolAdapter 的接口。

### 公共工具的所有权与快照失效

Worker 根据白名单和有效的 Skill 绑定得到可见工具名。生成快照时，ToolScope 按名称从 Host 的公共注册表读取当前定义，另行合入本 Worker 的私有工具。Worker 本地只保留包装规则、钩子和会话绑定等状态，不能把包装后的公共工具写入私有表。关闭 Worker 只释放本地资源和引用。

每步快照可以临时引用本步使用的定义，保存本步 Schema。对每个公共工具，快照同时记录下列两个标识。定义和注册身份必须来自同一次登记，防止生成快照期间同名重挂导致旧函数配上新身份。

| 标识 | 由谁维护 | 何时失效 |
| --- | --- | --- |
| 公共工具注册身份 | Host 按工具维护 | 撤销后原身份失效。替换或同名重新注册时，即使复用同一函数也分配新身份，所有 Worker 的旧调用均不能借用新定义 |
| Worker 权限版本 | ToolScope 按 Worker 和工具分别维护 | 本 Worker 的工具启停、执行包装或匹配的批次钩子发生变化时，只更新受影响工具的版本。禁用后再启用也不能恢复旧调用资格 |

准备批次和执行前，ToolScope 都要复核本步归属、当前可见范围和两个标识。公共定义已撤销或任一标识不匹配时，拒绝该工具尚未准入的旧调用。其他工具和其他 Worker 未发生变化的调用仍有效。Host 撤销公共注册后，所有 Worker 的后续查询立即排除该定义，旧快照中的引用不能延长调用资格。在途调用按下文的卸载流程收尾。

### 装配时交换的数据

- [`SkillSpec`](../../../../src/agent_org/harness/capabilities/tools/contracts.py) 的内存定义保留 `id`、`description`、`content`。文件型 Skill 沿用索引和按需读取，登记时无需把正文放进每个 Worker。
- [`ToolContribution`](../../../../src/agent_org/harness/capabilities/tools/plugins.py) 分别提供 `tools` 和 `skills`，保留资源所有权与停用检查。工具实现只在 `tools` 中提供一次。目标结构去掉 `SkillSpec.tools` 和 `ToolContribution.skill_tools` 携带的重复定义。
- `ToolSpec` 继续定义工具身份、函数和调用说明。插件清单只用名称引用本插件提供的工具。变更绑定只改清单，变更参数只改工具及引用旧参数的示例。

## 插件清单与绑定

下例为目标格式 `plugins/office/plugin.yaml`。Office 的 `skills/` 下有三个 Skill，可信插件工厂另行提供 `read_excel`、`write_excel` 和 `list_sheets` 三个工具。清单内的工具名不构成可执行入口。

```yaml
id: office
name: Office
description: 办公文档处理与财务分析
version: "1.0.0"

skills:
  excel-analysis:
    tools: [read_excel, write_excel]
  finance-analysis:
    tools: [read_excel]
  office-guide:
    tools: []
```

- `skills` 的键使用插件内的 Skill 名称。沿用[目录扫描](../../../../src/agent_org/harness/capabilities/skills/loader.py)得到的名称，外部按完整 ID 访问，例如 `office/excel-analysis`。独立的 `excel-analysis` 可以同时存在。归属以登记记录为准。
- `skills` 只补充绑定，不决定哪些 Skill 存在。省略整个 `skills`、未列出某个已发现的 Skill、未填写 `tools` 或使用 `tools: []`，都表示相应 Skill 没有配套工具。`list_sheets` 虽已注册，但没有任何 Skill 绑定它，因此不会出现在模型的可调用工具中。
- 装配时按插件 ID 核对实际提供的成员。清单引用不存在的 Skill、未知工具或其他插件的工具时拒绝本次装配，并指出插件、Skill 和出错的名称。不能仅凭其他插件碰巧注册了同名工具就认定绑定有效。
- 绑定描述成功加载一份 Skill 后由 Worker 注入哪些工具。它不要求两个工具同时可用，沿用[不新增工具之间强制依赖的决定](../../rejected/architecture/2026-12-21-tool-to-tool-dependencies.md)。

## 从全局装配到单次对话

### Host 装配

1. Host 通过 CapabilityManager 建立一份公共目录。PluginManager 发现清单，SkillManager 发现独立 Skill 和各插件目录内的 Skill。发现阶段只读声明和文档元数据，不执行插件脚本。
2. 装配已启用的可信插件时，PluginManager 取得该插件提供的定义和资源。CapabilityManager 将 SkillManager 发现的完整 ID 和该插件实际提供的工具名交给 PluginManager 核对绑定，再协调登记。插件 ID、完整 Skill ID 或公开工具名冲突时拒绝覆盖。全部成功后，Worker 才能看到这批成员。中途失败按相反顺序撤销本次新增项并释放资源。
3. 公共目录保存定义和归属。账号、凭证、连接以及需要依赖 Worker 的执行绑定留在对应 Worker。多个 Worker 共享定义时，不能共用某个 Worker 的登录状态或清理回调。

### Worker 白名单与模型可见范围

Host 创建 Worker 时决定授权上限。三类候选项都从同一 Host 的公共目录取得。下表是目标展示方式，具体提示词和模型入口留到工具阶段。

| 白名单 | 配置时从哪里取得候选项 | 当前对话向模型提供什么 |
| --- | --- | --- |
| 独立 Skill | SkillManager 的独立条目 | 名称和简介，按名读取后返回正文及可用的资源位置 |
| 插件 | PluginManager 的插件 ID、名称和简介 | 获准插件及其 Skill 的摘要。详情可展示绑定和 Skill 加载状态，只有已生效的绑定才能贡献插件工具 Schema |
| 内置工具 | [内置清单](../../../../src/agent_org/harness/capabilities/tools/builtin/manifest.json)装配到 ToolRegistry 的工具 | 由宿主配置和本步筛选确定的工具 Schema。内置工具只按这一类配置，避免内部插件开关 ID 引起重复授权 |

白名单限定可加载的 Skill 范围。Worker 取当前有效的已加载 Skill 所绑定工具的并集，ToolScope 只能在这个范围内进一步筛选插件工具。模型可以调用本步已发布的工具。调用未发布工具不能触发加载，实际操作仍须通过后端授权。

### 同一插件在不同对话中的加载结果

以下各行从新的 Worker 开始，均已允许 Office 和必要的内置入口。表中只列插件工具，假定本步没有额外筛选。

| 模型操作 | 已交付的 Skill 正文 | 下一步新增的工具 |
| --- | --- | --- |
| 报价 Worker 读取 `office/excel-analysis` | 仅表格分析 | `read_excel`、`write_excel` |
| 财务 Worker 读取 `office/finance-analysis` | 仅财务分析 | `read_excel` |
| 纪要 Worker 读取 `office/office-guide` | 仅办公指南 | 无 |
| 只查看 Office 详情 | 无 | 无 |

模型通过 [`skill(name)`](../../../../src/agent_org/harness/capabilities/tools/builtin/common/skill.py) 按完整 ID 加载。财务 Worker 只加载 `office/finance-analysis` 时不能单独添加 `write_excel`。如果它随后加载同样获准的 `office/excel-analysis`，Worker 会按第二份 Skill 的绑定新增 `write_excel`。因此，整插件授权不能保证财务 Worker 始终只读。

### 读取与发布的顺序

1. Worker 按当前归属和白名单检查完整 ID。列目录、查详情、读取正文、查询资源位置及恢复历史都遵守同一范围。被禁用的插件不能通过猜测 ID 访问。
2. SkillManager 读取指定正文并复核文件归属。内存 Skill 无文件位置。工具示例由[现有文档渲染逻辑](../../../../src/agent_org/harness/capabilities/tools/documentation.py)按获准的已登记定义校验，在交付时按模型协议渲染，校验过程无须把工具提前发布给模型。
3. Worker 在提交结果前复核当前资格。正文和示例都能交付时，才记录已读 ID 并应用清单绑定。读失败不增加可见工具，重读失败保留上次成功状态。新增工具只进入下一步的候选集合。
4. 同一 Worker 先读财务分析、再读表格分析，`read_excel` 只出现一次。若表格分析的绑定失效，仍保留财务分析需要的 `read_excel`。无需维护工具引用计数。

## 停用、卸载与恢复

| 操作或故障 | 处理边界 |
| --- | --- |
| Worker 停用 Office | 只撤销本对话对 Office 的访问，移除相应绑定注入的工具。已交付的历史消息无法收回 |
| Host 停用或卸载插件 | 先暂停该插件的新调用并核对受影响的 Worker、在途调用和停用条件。检查被拒时恢复接收调用，保留原有注册、有效绑定和撤销句柄，允许重试。确认在途调用已结束后统一撤回成员，使旧快照中对应的工具失效，再释放插件持有的资源 |
| 文件丢失、为空或路径越界 | 拒绝本次读取。返回资源位置不授予读文件或运行脚本的权限。建议沿用索引在重启时刷新、正文在显式重读时更新的规则 |
| 读取时撤权、卸载或关闭 Worker | 若变更先完成，迟到的读取结果不得写回正文或重新开放工具。重新挂载同名插件不能使旧快照恢复资格 |
| Worker 关闭或同名重开 | 释放私有登记与执行资源，不改变其他 Worker 和公共定义。同名新实例不继承旧实例的运行状态 |
| [会话恢复](../../../../documents/subsystems/worker.md#恢复已读-skill) | 以当前目录和权限复核历史 ID。不得因重放历史重新注册工具或绕过插件停用。缺少正文时允许按名重读 |

## 与现有实现的差距

以下是基于 `42c850e` 代码和内存隔离实验确认的迁移约束，尚未验证目标架构。

- [公共目录](../../../../src/agent_org/harness/capabilities/manager.py)已由 Host 共享，但 [WorkerRuntime](../../../../src/agent_org/harness/runtime.py) 仍各自创建 SkillManager 和 PluginBindings。前者持有 Worker 的锁和已读状态，后者复制公共插件表。共享管理器之前需要把这些私有状态留在 Worker，并确保卸载对已创建的 Worker 生效。
- [`ToolNamespace.renew()`](../../../../src/agent_org/harness/capabilities/tools/registry.py) 复制注册条目，仍引用原 `ToolSpec`。`restrict(transform=...)` 会把包装后的定义写入私有表。隔离实验中，直接撤销公共注册后，经历过启停或包装的 Worker 仍能查到工具，旧快照也通过了[准入检查](../../../../src/agent_org/harness/tool_scope.py)。迁移时两条路径都要避免私有条目遮蔽公共表的变更。
- [SkillManager](../../../../src/agent_org/harness/capabilities/skills/manager.py) 的旧版读取路径会安装插件，[PluginBindings](../../../../src/agent_org/harness/capabilities/plugins/manager.py) 又会调用 Skill 校验。两个 Skill 各自携带同一工具时，工厂装配报重名。改为插件统一提供一次工具后，两个 Skill 都可读取。
- 已登记且启用的工具即使未被本步选中，引用它的示例也能读取。缺少定义时，现有渲染会报 `TOOL_DOCUMENTATION_DEPENDENCY_MISSING`。迁移时保留示例正确性检查，避免把“尚未发布”当作“缺少定义”。
- [工厂会话的撤销逻辑](../../../../src/agent_org/harness/capabilities/tools/plugins.py)会先取走撤销句柄。模拟 `before_disable` 拒绝后，两个 Skill 已消失，工具仍可调用，重试也未清除。停用检查必须发生在消耗撤销句柄之前。
- 现有 `state.get_skill_path()` 只核对文件和路径归属。经 Worker 查询时还要复核可见范围。[会话续聊](../../../../src/agent_org/harness/session.py)目前会调用 `on_skill_read()`，迁移后不能把恢复历史当作一次新的加载请求。

## 实施顺序与验收

| 阶段 | 可观察的验收结果 |
| --- | --- |
| 先做共享管理器和清单 | 同一 Host 的两个 Worker 复用一份索引，不同 Host 互相隔离。用临时目录和模拟贡献验证 YAML、无绑定、共享引用、重名、未知成员及失败回滚。查列表和详情不改变已读 ID 或工具集合 |
| 验证公共定义与局部变更 | 让 A 禁用再启用同一工具，B 保持不变，C 对该工具应用包装。三者私有表均无该公共条目。只有 A、C 对应工具的旧调用失效，B 和无关工具不受影响。三者重新取得快照后由 Host 撤销工具，所有 Worker 均查不到该工具，撤销前的快照在同名重挂后仍不能调用它 |
| 再接入绑定与发布 | 用模拟模型逐行回放 Office 示例，验证[按名加载工具被拒、重复加载去重和本步过滤](2026-12-22-plugin-tools-via-skills.md#验收条件)。另一 Worker 的目录与快照不受影响。新增工具或更改参数只修改插件及相关示例，ToolAdapter 接口保持不变 |
| 验证卸载和恢复 | 模拟停用被拒、在途调用、成功重试、同名重挂、失效快照和检查点恢复。失败前后的目录保持一致，成功后旧调用被拒，无会话资源泄漏 |

现有[目录发现](../../../../tests/test_skill_catalog.py)、[正文交付](../../../../tests/test_skill_delivery.py)、[插件装卸](../../../../tests/test_tool_scope.py)和[共享工具](../../../../tests/test_shared_tools.py)用例可用于核对兼容性。现行接口与限制仍以[子系统文档](../../../../documents/subsystems/skills-and-plugins.md)为准。

## 实施前待定

- **清单和接口迁移**以 `plugin.yaml` 为目标。旧 `plugin.json`、[显式目录](../../../../documents/subsystems/skills-and-plugins.md#显式目录与函数列表)和内存 Skill 的配套工具字段是否保留过渡期，尚未决定。建议同一插件同时出现两份清单时明确报错。内置工具的 `manifest.json` 不在本次迁移范围。
- **装配时机**可以先按启动成本评估。建议 Host 启动时装配已启用的可信插件，依赖账号或工作区的资源按 Worker 延迟创建。是否支持运行中首次装配仍待确定。
- **重新启用与续聊**时建议保留可核对的已读记录，撤权后重新启用时要求重新加载 Skill。若要跨重启恢复有效绑定，需先确认当前插件和绑定仍匹配，防止仅靠旧 Skill 名称激活后来新增的工具。
