# Skill 与插件目录

目录以 [src/agent_org/harness/capabilities/](../../src/agent_org/harness/capabilities/) 为基准。独立 Skill 放在 `skills/`，插件及其 Skill 和工具放在 `plugins/`，内置工具放在 `tools/builtin/`。宿主默认扫描前两个目录中的文档和清单。只有宿主显式提供的工厂才能贡献目录插件工具。

## 目录结构

下图省略初始化文件和测试。尖括号标出可添加的目录。仓库中的 `skills/` 和 `plugins/` 目前只有加载和管理代码，未附带独立 Skill 或目录插件。下文的 `code-review` 和 `office` 均为示例。不同启动参数的加载范围见[加载方式](#加载方式)。

```text
Agent-org/
└── src/agent_org/
    ├── harness/
    │   └── capabilities/                    # 能力管理层
    │       ├── manager.py                   # 宿主统一入口
    │       ├── mcp/
    │       │   ├── client.py                # Worker 的 MCP 连接
    │       │   └── remote_tools.py          # 远端工具映射
    │       ├── skills/
    │       │   ├── <技能名>/
    │       │   │   └── SKILL.md
    │       │   ├── loader.py                # 发现技能文件和名称
    │       │   └── manager.py               # 公共 Skill 索引与读取
    │       ├── plugins/
    │       │   ├── <插件 ID>/
    │       │   │   ├── plugin.yaml 或 plugin.json
    │       │   │   ├── skills/<技能名>/SKILL.md
    │       │   │   └── tools/               # 工具存放约定，不自动装配
    │       │   ├── loader.py                # 路径校验和旧版插件清单解析
    │       │   └── manager.py               # 公共插件登记和绑定校验
    │       └── tools/
    │           ├── builtin/
    │           │   ├── manifest.json        # 内置工具清单
    │           │   ├── arguments.py         # 共享参数约束和调用协议
    │           │   ├── common/
    │           │   │   ├── skill.py
    │           │   │   └── view_image.py
    │           │   ├── filesystem/
    │           │   │   ├── read_file.py
    │           │   │   └── write_file.py
    │           │   ├── shell/
    │           │   │   └── powershell.py
    │           │   └── jobs/
    │           │       ├── read_job_output.py
    │           │       ├── write_stdin.py
    │           │       ├── wait_job.py
    │           │       ├── cancel_job.py
    │           │       └── list_jobs.py
    │           ├── adapter.py               # 工具调用入口
    │           ├── loading.py               # 包内能力目录位置
    │           └── ...
    └── sandbox/                             # Windows 沙箱底层实现
```

## 内置工具目录

[内置清单](../../src/agent_org/harness/capabilities/tools/builtin/manifest.json)的 `plugins` 数组有 10 项，每项对应一个工具。`module` 是相对于 `agent_org.harness.capabilities.tools.builtin` 的模块名，`function_name` 是入口函数名。例如 `shell.powershell` 对应 [shell/powershell.py](../../src/agent_org/harness/capabilities/tools/builtin/shell/powershell.py)。工具开关使用清单中的 ID，例如 `builtin.skills` 和 `sandbox.powershell`。

默认配置下，Worker 可发现 `common/` 中的 `skill`、`view_image` 和 8 个沙箱工具。[内置工具装配](../../src/agent_org/harness/capabilities/tools/builtin/__init__.py)读取清单中指定的函数，根据 [`@tool` 声明](tool-usage.md#声明沙箱工具)识别沙箱工具。每个 Host 在装配时生成自己的定义并固定配置。独立调用方通过 [sandbox_definitions()](tool-adapter.md#直接接入沙箱) 取得相同的八个工具定义。沙箱挂载和权限不影响目录，具体操作由后端授权。

## 独立 Skill 目录

每个独立 Skill 在 [skills/](../../src/agent_org/harness/capabilities/skills/) 下占一个子目录。例如创建 `skills/code-review/SKILL.md`，内容可以写成下面这样。

```markdown
---
name: code-review
description: 审查代码变更时核对行为差异、风险和回归测试。
---
先阅读变更，再核对对应测试。按影响程度列出发现的问题。
```

[技能加载器](../../src/agent_org/harness/capabilities/skills/loader.py)从文件开头的 `---` 元数据块中读取单行 `name` 和 `description` 字段。名称缺省时使用父目录名。如果文件首行是一级标题，如 `# 审查代码`，加载器用标题文字作简介。没有简介时使用技能名。模型调用 `skill` 时传入 `{"name":"code-review"}`。

| 文件或目录 | 用途 |
| --- | --- |
| `SKILL.md` | 写明名称、简介、适用场景和操作步骤，按需引用同目录下的资源 |
| `scripts/` | 存放可按需运行的脚本 |
| `references/` | 存放规则、接口文档等参考资料 |
| `assets/` | 存放生成交付物时直接使用的模板、图片等素材 |

## 插件目录

每个插件在 [plugins/](../../src/agent_org/harness/capabilities/plugins/) 下占一个子目录。以下为 Office 插件的示例结构。

```text
office/
├── plugin.yaml 或 plugin.json
├── skills/
│   ├── excel-analysis/
│   │   ├── SKILL.md
│   │   ├── scripts/
│   │   │   └── analyze.py
│   │   ├── references/
│   │   └── assets/
│   └── word-writing/
│       └── SKILL.md
└── tools/
    ├── excel.py
    └── word.py
```

文档型插件可以在根目录创建 `plugin.json`，按需添加同级的 `skills/` 和 `tools/`。清单的 `id`、`name` 和 `description` 均为非空字符串，[`description` 最多 80 个字符](../../src/agent_org/harness/plugin_metadata.py)。以下是 `office/plugin.json` 的最小示例。

```json
{
  "id": "office",
  "name": "Office",
  "description": "提供表格分析和文档编写流程。"
}
```

插件内的技能按 `<插件 ID>/<技能名>` 发布。前缀取自清单的 `id`，建议目录与 ID 同名。插件 ID 必须唯一，也不能与内置清单中的开关 ID 重名。例如模型用 `{"name":"office/excel-analysis"}` 读取插件的表格分析流程。宿主通过 `host.open_worker("纪要", plugins={"office": False})` 禁用该插件后，此 Worker 的目录和读取入口都不提供它的技能。

## 脚本与工具的存放位置

**按项目约定，Skill 目录存放操作说明和配套脚本，供模型调用的自定义工具随插件存放。** 例如，`excel-analysis/SKILL.md` 可以说明如何在该目录下运行 `python scripts/analyze.py report.xlsx`。读取文档不会切换工作目录或扩大沙箱权限，运行命令和读写资源仍需相应工具及路径授权。

多个 Skill 共用的 `read_excel` 可以在 `office/tools/excel.py` 中实现一次。只有宿主另行注册并向当前 Worker 提供该工具后，模型才能调用它。

## 加载方式

### 目录插件与工具绑定

在插件根目录使用 `plugin.yaml` 声明绑定。下例要求目录包含 `excel-analysis` 和 `word-writing` 两份技能。一个目录同时存在两种清单时拒绝启动。

```yaml
id: office
name: Office
description: 表格与文档处理
skills:
  excel-analysis:
    tools: [read_excel, write_excel]
  word-writing:
    tools: []
```

宿主在启动时用 `Host(plugin_factories={'office': create})` 显式传入可信工厂。`create(context)` 接收 [ToolPluginContext](../../src/agent_org/harness/capabilities/tools/plugins.py)，返回 `ToolContribution(tools=(read_excel, write_excel))`。资源通过 `context.own(...)` 登记。目录插件的 Skill 来自文件，工厂只提供工具、资源和可选的 `before_disable` 检查。工具定义只登记一次，可供多份 Skill 引用。绑定引用未知 Skill、其他插件或缺少实现的工具、清单重名、工具重名时，启动失败并按逆序释放资源。

`host.open_worker()` 的 `allowed_skills`、`allowed_plugins` 和 `allowed_builtins` 分别接受独立 Skill 的完整 ID、插件 ID 和内置工具名集合。省略或传入 `None` 沿用目录范围，空集合禁止该类。插件开关只能在上限内生效。允许一个目录插件后，该插件的所有技能都可读。只读业务仍需后端禁止写操作。

`state.plugin_details()` 只提供获准目录插件的简介、成员和绑定。模型只能用 `skill(name)` 选择技能。成功读取后，下次请求可包含所有有效绑定的工具并集，宿主还能按步筛选。未声明绑定、工具列表为空或仅在正文中提到工具都不会增加可调用工具。首次失败不开放工具，重读失败保留上次成功状态。禁用后再启用、重新打开会话或恢复历史时，带绑定的技能须重新读取。

`host.capabilities.unload_plugin('office')` 卸载公共目录插件。在途调用或停用检查拒绝时保留登记与资源，调用方可重试。成功时所有 Worker 的旧快照均失去该插件的调用资格。再次装配目录插件需要重启宿主。[隔离用例](../../tests/test_capability_packages.py)覆盖跨会话隔离、装配失败、历史恢复和撤销。

### 默认扫描与按名读取

1. 创建默认宿主时，[能力管理器](../../src/agent_org/harness/capabilities/manager.py) 协调扫描 `skills/*/SKILL.md` 及插件下的 [YAML 或 JSON 清单](../../src/agent_org/harness/capabilities/plugins/packages.py)，再扫描每个清单所在目录下的 `skills/*/SKILL.md`。每个 `*` 只匹配一级子目录。扫描只登记插件元数据和技能索引，不执行脚本，也不按旧版清单字段导入 Python 工具。
2. 完整技能名必须唯一。独立的 `quote` 和插件的 `office/quote` 可以并存，两个独立技能都声明 `quote` 会导致宿主初始化失败。新增条目或修改名称、简介后需重启宿主。
3. [会话技能状态](../../src/agent_org/harness/worker_skills.py)根据所属插件、配套工具开关和服务绑定筛选目录。共享 [SkillManager](../../src/agent_org/harness/capabilities/skills/manager.py) 每次按名读取文件型 Skill 时从磁盘加载正文。[模型调用与返回格式](tool-usage.md#skill)说明资源定位和精确名称要求。

### 配套工具与激活

通过 `state.register_skills()` 登记的内存 Skill 不能与已有条目同名。加载带配套工具的技能时先检查示例和依赖，首次激活通过 Worker 注册工具。读取时按激活后的目录渲染示例，失败时撤回本次激活或恢复此前正文。重读会更新正文，工具只注册一次。新工具从下一步快照起才可发布。撤销本次内存注册或用 `release_skill_tools()` 解除匹配的绑定时，清除对应的激活记录和正文，并撤销配套工具。重启时按[会话恢复规则](worker.md#恢复已读-skill)重新检查可用范围。

### 显式目录与函数列表

[`CapabilityManager`](../../src/agent_org/harness/capabilities/manager.py) 在下列两种配置下均保留包内的 8 个沙箱工具定义，跳过默认 Skill 和插件扫描，也不自动提供 `skill` 和 `view_image`。

- `Host(skills_directory=directory)` 按旧版规则读取可信目录。`common/plugin.json` 和 `common/*/plugin.json` 声明常驻工具。其余 `*/plugin.json` 用 `id` 标识 Skill，用 `skill` 指定相对正文路径，如 `guide.md`。旧版常驻工具可在装配时导入 Python，带配套工具的 Skill 在读取时激活工具。若 Worker 提供了 `runtime_services`，这类 Skill 必须已有对应的工具绑定才能使用。
- `Host(functions=[echo])` 直接注册给定的同步函数。即使传入空列表也跳过目录扫描。若同时指定 `skills_directory`，宿主仍检查目录是否存在，但只用函数列表装配常驻项。

旧目录清单的 `name` 和 `description` 描述插件，有配套函数时声明 `registry_path` 和 `function_name`。相对路径必须指向插件目录内的文件。[旧版加载器](../../src/agent_org/harness/capabilities/plugins/loader.py)解析入口、依赖、说明和停用回调。包含绑定函数或停用回调的常驻插件按 Worker 安装。`bind_tool_adapter(binding)` 只接收[只读身份](../../src/agent_org/harness/capabilities/plugins/legacy.py) `binding.worker_id`。使用其他运行时字段、注册方法或会话服务的旧插件需要迁移。未提供 `runtime_services` 时，旧目录 Skill 首次激活可在宿主进程中导入 Python 模块。提供 `sandbox_skill_tools` 必须同时提供 `runtime_services`，且绑定函数的名称和顺序须与声明匹配。可信代码应放在 Worker 无权修改的位置。导入失败时清理模块引用，关闭时由各自的绑定和公共目录回收所加载的模块。

### 显式插件工厂

[`ToolPluginRegistry.discover()`](../../src/agent_org/harness/capabilities/tools/plugins.py) 可从 `agent_org.tools` 入口点发现工厂。[`ToolPluginSession.mount()`](../../src/agent_org/harness/plugin_session.py) 通过上下文向工厂提供声明的服务。[插件登记](../../src/agent_org/harness/capabilities/plugins/manager.py)核对插件 ID、常驻工具、按需工具和 Skill 的归属，拒绝重复 ID 和成员冲突。`attach()` 将插件装配到指定 Worker，试算失败时撤销新增内容。调用返回的 `detach` 可解除本次装配。工厂会话由持有方负责关闭，按逆序撤销装配并释放上下文资源。

宿主如何配置可见范围见[插件开关与作用域](tool-usage.md#插件开关与作用域)。默认目录扫描不提供模型侧的 `plugin` 启动工具。
