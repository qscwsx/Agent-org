# Agent Note: SkillManager 与 PluginManager 的职责和 Worker 加载边界

Status: proposed

## 问题

报价和纪要两个 Worker 共用一个 Host。报价只需要 `office/quote`，纪要只需要 `office/minutes`。两者怎样共用一份插件清单和 Skill 索引，各自决定加载哪些内容？报价读过一份说明、停用 Office 或退出后，纪要的目录和已读内容应怎样变化？

## 已确定的方向

- 在同一个 Host 内共享 SkillManager 和 PluginManager。各 Worker 独立选择和加载，互不改变对方的状态。不同 Host 各自管理自己的目录和生命周期。
- 先做两个管理器。后续希望模型能查插件、查看其中的 Skill 和工具，再按需挑选工具。本阶段只讨论管理器能提供哪些目录信息和读取能力，暂不新增模型工具、接入插件工具或改动工具发布与执行逻辑。
- [Worker 权限与插件启动](2026-12-14-worker-access-and-plugin-startup.md)继续讨论授权策略和插件启动。该提案中的权限表、`active_plugins` 和模型侧 `plugin` 接口仍待讨论。本议题可独立验证，不以这些接口落地为前提。

## 现有实现与拆分理由

[CapabilityManager](../../../../src/agent_org/harness/capabilities/manager.py) 已为 Host 创建共享的 [ToolCatalog](../../../../src/agent_org/harness/capabilities/tools/loading.py)。默认扫描登记独立 Skill、插件清单和插件内 Skill，扫描时不导入插件工具。[WorkerRuntime](../../../../src/agent_org/harness/runtime.py) 仍为每个 Worker 创建以下两个对象。

- [SkillManager](../../../../src/agent_org/harness/capabilities/skills/manager.py) 引用公共索引，同时持有一个 Worker 的锁、私有 Skill、已读正文和清理回调。直接共享该实例会混用不同 Worker 的状态。
- [PluginBindings](../../../../src/agent_org/harness/capabilities/plugins/manager.py) 复制公共插件登记表，维护本 Worker 的开关、私有注册和资源。它还承担工具装配与撤销，迁移公共目录时需要保留这些现有职责的归属。

可以借鉴 DSH [Skill 注册表](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/skill/skill/README.md)区分共享来源与局部来源的做法。这里沿用 Host 和 Worker 两层，复用现有目录扫描和 Worker 生命周期。

## 建议的职责划分

| 组件 | 负责的操作和数据 | 交接边界 |
| --- | --- | --- |
| Host / CapabilityManager | 每个 Host 创建一对管理器，协调公共目录初始化，回收所有 Worker 后释放共享资源 | 保留 Host 对 Worker 的创建、归属核对和关闭职责。复用现有加载入口，避免 ToolCatalog 与两个管理器分别扫描同一目录 |
| PluginManager | 发现和校验插件清单，维护插件 ID、名称、简介及所属 Skill 的完整 ID，提供插件列表与详情 | 向 SkillManager 提供插件 ID 和技能目录。用返回的完整 ID 建立成员关系，详情中的 Skill 简介取自同一份 Skill 索引 |
| SkillManager | 统一索引独立及插件内 Skill，校验完整 ID，提供名称、简介、按名读取的正文和资源位置 | 读取时重新校验文件归属。插件成员按登记的归属查询，避免根据字符串前缀推断权限。每次读取只处理指定 Skill |
| WorkerRuntime | 保存本实例的插件选择、私有登记、已读 ID、已加载正文及清理句柄。按当前可用范围筛选查询结果，读取成功后才更新状态 | 现有 Worker 入口继续委派给管理器。列目录、查详情、按名读取及恢复共用同一套可见性判断。私有内容和会话相关的渲染结果留在本 Worker |

### 从发现到读取

1. Host 初始化时先校验插件清单，再合并独立和插件内的 Skill 索引。两边都成功后才向 Worker 提供公共目录。新增 Worker 复用同一份定义。
2. Worker 查询插件列表得到 ID 和简介。查询详情只返回该 Worker 可见的成员摘要。目录查询不交付正文、文件路径或脚本，也不改变已读状态。
3. Worker 按完整 ID 请求正文。Host 按[已登记的实例](../../../../src/agent_org/host/application.py)核对归属，Worker 检查当前可用范围。SkillManager 定位来源并读取，Worker 完成本次校验和渲染后记录成功。独立 Skill 跳过插件归属检查。
4. 关闭 Worker 时清理它的私有登记和已读状态。其他 Worker 继续使用公共定义。共享管理器不持有某个默认 Worker，也不按可复用的 Worker ID 查找上一次实例的状态。

## 需要讨论的边界

### 一、读取插件内 Skill 前是否需要显式加载插件

假设报价 Worker 可以看到 Office 和 `office/quote`。下面两种方案对“加载插件”的含义不同。

| 选择 | 查完详情后直接读取 `office/quote` | 对状态和接口的影响 |
| --- | --- | --- |
| A. 允许按需直接读取（建议） | 只读取这一个 Skill，`office/minutes` 保持未读 | Worker 记录插件开关和已读 Skill。纯目录插件无需再保存一份启动状态 |
| B. 要求先加载插件 | 返回尚未加载，Worker 显式加载 Office 后才可读取。加载本身不读取所有正文 | 能区分可发现和已加载的插件，需要定义加载、卸载、重启恢复及直接按名访问的规则 |

建议先选 A。现有目录插件已经可以按名读取，纯说明类插件没有必须先初始化的资源。若希望 Worker 能浏览插件但暂不让其成员进入可读目录，B 可以表达这层选择。无论哪种方案，禁用插件后都不能通过猜测完整 ID 取得正文。

### 二、插件成员怎样进入 Worker 的 Skill 目录

建议沿用[现有开关规则](../../../../documents/subsystems/tool-usage.md#插件开关与作用域)和完整 ID。对默认目录，未指定开关的插件按现行行为参与筛选。以下按方案 A 比较，表中“可见”指经 Worker 查询获得的结果。

| 场景 | 建议的查询和读取结果 |
| --- | --- |
| 独立 `quote` 与 `office/quote` 同时存在 | 两项可并存，按完整 ID 精确读取。停用 Office 不影响独立项 |
| Office 有多个 Skill | 插件详情和 Skill 目录对同一成员给出相同的 ID 和简介。查看详情不标记已读，读一个成员不加载其他成员 |
| 插件没有 Skill | 允许查看获准插件的基本信息，成员列表为空。没有可见成员时不透露被过滤的名称和数量 |
| Worker 禁用 Office | 该 Worker 的插件列表、详情和 Skill 目录均隐藏对应项。按名读取和查询资源位置也须拒绝，错误信息不泄露路径 |
| Worker 私有登记与公共项同名 | 同一 Worker 内拒绝覆盖，批量登记失败不保留部分条目。不同 Worker 可各自使用同名私有项 |

另一个选择是仅在插件详情中展示成员，缩短默认 Skill 目录。当前模型依赖 Skill 目录发现名称，插件查询工具又暂不实施，先隐藏成员会让模型失去发现入口。建议本阶段保留现有展示方式。

### 三、谁可以取得资源路径

现有 `read_skill()` 经 `on_skill_read()` 检查插件开关后才读取文件。宿主也可以直接调用 `state.get_skill_path()`，该入口核对文件存在及路径归属，但没有单独复核插件开关。当前模型的 `skill` 工具走正文读取流程。

建议将目录扫描所需的原始路径留给管理器内部。经 Worker 访问时，正文和资源位置使用同一判断，停用插件后直接查路径也应失败。内存 Skill 只有正文，不能借用同名文件的位置。即便成功取得文件位置，读取配套资源仍须遵守沙箱权限。

### 四、状态变化和失败由谁处理

| 边界 | 建议行为与理由 |
| --- | --- |
| 公共清单无效、插件 ID 或完整 Skill ID 重复 | Host 初始化失败并回收已建资源，避免插件详情指向另一份正文。私有登记失败只影响发起登记的 Worker |
| 新增文件、修改简介或正文 | 沿用[目录加载规则](../../../../documents/subsystems/skills-and-plugins.md#默认扫描与按名读取)。索引变更重启 Host 生效，显式重读取得当前正文。共享目录不缓存某个 Worker 渲染过的结果 |
| 文件消失、为空、越界或渲染失败 | 本次读取失败。首次失败不记已读，重读失败保留上次成功记录，不把旧正文作为本次成功结果 |
| 读取中停用插件或关闭 Worker | 由 Worker 协调读取与状态变更。停用或关闭先完成时，迟到的读取不得重新写入已读状态。已交付的历史消息无法收回 |
| 停用后重新启用 | 停用期间已读项不得出现在有效集合中。重新启用时是恢复旧记录还是要求重读，需要单独确定。前者保留连续性，后者避免沿用已变更的正文 |
| 关闭后以同一 ID 重开，或从检查点恢复 | 新实例初始不继承旧实例的私有内容。显式[恢复会话](../../../../documents/subsystems/worker.md#恢复已读-skill)时按当前目录复核历史 ID，缺失或已禁用项不能靠历史恢复资格 |

## 兼容范围与验收

默认目录中的纯文档 Skill 是本阶段的主要验收对象。[显式目录与函数列表](../../../../documents/subsystems/skills-and-plugins.md#显式目录与函数列表)和[插件工厂](../../../../documents/subsystems/skills-and-plugins.md#显式插件工厂)仍走各自现有入口。旧版和内存 Skill 可能在读取时激活配套工具，这些绑定与撤销逻辑仍归各自 Worker。本阶段不把这种行为扩展到普通目录插件，也不移除旧接口。

以下为实施后的验收场景，使用临时目录和隔离 Worker。涉及未决选择的预期按上文建议填写，决定变化时同步调整。

1. 同一 Host 创建报价与纪要，两个 Worker 引用同一对管理器，公共目录只扫描一次。再建另一个 Host，两对管理器互相独立，拒绝跨 Host 的 Worker 访问。
2. 两个 Worker 都能查看 Office。报价只读 `office/quote`，纪要只读 `office/minutes`。交错查询并停用报价的 Office，核对两个 Worker 的列表、详情、直接读取、资源位置和已读集合。纪要继续可读。
3. 分别构造同名冲突、空插件、私有登记失败、文件被移走和路径越界。核对失败后的公共目录、私有登记和上次成功记录，确认查询无副作用。
4. 交错执行读取与停用、关闭，随后以同一 ID 重开。分别验证空白重开和显式恢复，确认旧实例、旧回调和已失效的历史 ID 都不能改变新实例。
5. 复用[目录发现](../../../../tests/test_skill_catalog.py)、[正文交付与恢复](../../../../tests/test_skill_delivery.py)和[插件装卸](../../../../tests/test_tool_scope.py)用例核对兼容性。另行补测共享管理器的实例归属、插件详情与并发边界。
