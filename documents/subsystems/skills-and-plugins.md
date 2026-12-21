# Skill 与插件目录

目录以 [src/agent_org/harness/capabilities/](../../src/agent_org/harness/capabilities/) 为基准。独立 Skill 放在 `skills/`，插件及其 Skill 和工具放在 `plugins/`，内置工具放在 `tools/builtin/`。宿主默认扫描前两个目录中的文档和清单，不会自动导入插件工具。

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
    │       │   └── manager.py               # Worker 的 Skill 读取与激活
    │       ├── plugins/
    │       │   ├── <插件 ID>/
    │       │   │   ├── plugin.json
    │       │   │   ├── skills/<技能名>/SKILL.md
    │       │   │   └── tools/               # 工具存放约定，不自动装配
    │       │   ├── loader.py                # 路径校验和旧版插件清单解析
    │       │   └── manager.py               # 工具装配和 Worker 插件开关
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
    │           ├── loading.py               # 默认目录扫描和旧版目录装配
    │           └── ...
    └── sandbox/                             # Windows 沙箱底层实现
```

## 内置工具目录

[内置清单](../../src/agent_org/harness/capabilities/tools/builtin/manifest.json)的 `plugins` 数组有 10 项，每项对应一个工具。`module` 是相对于 `agent_org.harness.capabilities.tools.builtin` 的模块名，`function_name` 是入口函数名。例如 `shell.powershell` 对应 [shell/powershell.py](../../src/agent_org/harness/capabilities/tools/builtin/shell/powershell.py)。工具开关使用清单中的 ID，例如 `builtin.skills` 和 `sandbox.powershell`。

默认配置下，Worker 可发现 `common/` 中的 `skill`、`view_image` 和 8 个沙箱工具。[内置工具装配](../../src/agent_org/harness/capabilities/tools/builtin/__init__.py)按 [TOOL_OPERATIONS](../../src/agent_org/sandbox/session.py) 选择[透传凭证的包装器](../../src/agent_org/harness/capabilities/tools/builtin/sandbox.py)。独立调用方通过 [sandbox_definitions()](tool-adapter.md#直接接入沙箱) 取得相同的八个工具定义。沙箱挂载和权限不影响目录，具体操作由后端授权。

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
├── plugin.json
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

在插件根目录创建 `plugin.json`，按需添加同级的 `skills/` 和 `tools/`。清单的 `id`、`name` 和 `description` 均为非空字符串，[`description` 最多 80 个字符](../../src/agent_org/harness/plugin_metadata.py)。以下是 `office/plugin.json` 的最小示例。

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

### 默认扫描与按名读取

1. 创建默认宿主时，[`ToolCatalog`](../../src/agent_org/harness/capabilities/tools/loading.py) 扫描 `skills/*/SKILL.md` 和 `plugins/*/plugin.json`，再扫描每个清单所在目录下的 `skills/*/SKILL.md`。每个 `*` 只匹配一级子目录。扫描只登记插件元数据和技能索引，不执行脚本，也不按旧版清单字段导入 Python 工具。
2. 完整技能名必须唯一。独立的 `quote` 和插件的 `office/quote` 可以并存，两个独立技能都声明 `quote` 会导致宿主初始化失败。新增条目或修改名称、简介后需重启宿主。
3. [`SkillManager`](../../src/agent_org/harness/capabilities/skills/manager.py) 根据所属插件、配套工具开关和服务绑定筛选目录。文件型 Skill 每次按名读取时从磁盘加载正文。[模型调用与返回格式](tool-usage.md#skill)说明资源定位和精确名称要求。

### 配套工具与激活

通过 `state.register_skills()` 登记的内存 Skill 不能与已有条目同名。加载带配套工具的技能时先检查示例和依赖，首次激活通过 Worker 注册工具。读取时按激活后的目录渲染示例，失败时撤回本次激活或恢复此前正文。重读会更新正文，工具只注册一次。新工具从下一步快照起才可发布。撤销本次内存注册或用 `release_skill_tools()` 解除匹配的绑定时，清除对应的激活记录和正文，并撤销配套工具。重启时按[会话恢复规则](worker.md#恢复已读-skill)重新检查可用范围。

### 显式目录与函数列表

[`CapabilityManager`](../../src/agent_org/harness/capabilities/manager.py) 在下列两种配置下均保留包内的 8 个沙箱工具定义，跳过默认 Skill 和插件扫描，也不自动提供 `skill` 和 `view_image`。

- `Host(skills_directory=directory)` 按旧版规则读取可信目录。`common/plugin.json` 和 `common/*/plugin.json` 声明常驻工具。其余 `*/plugin.json` 用 `id` 标识 Skill，用 `skill` 指定相对正文路径，如 `guide.md`。旧版常驻工具可在装配时导入 Python，带配套工具的 Skill 在读取时激活工具。若 Worker 提供了 `runtime_services`，这类 Skill 必须已有对应的工具绑定才能使用。
- `Host(functions=[echo])` 直接注册给定的同步函数。即使传入空列表也跳过目录扫描。若同时指定 `skills_directory`，宿主仍检查目录是否存在，但只用函数列表装配常驻项。

旧目录清单的 `name` 和 `description` 描述插件，有配套函数时声明 `registry_path` 和 `function_name`。相对路径必须指向插件目录内的文件。[旧版加载器](../../src/agent_org/harness/capabilities/plugins/loader.py)解析入口、依赖、说明和停用回调。包含绑定函数或停用回调的常驻插件按 Worker 安装。未提供 `runtime_services` 时，旧目录 Skill 首次激活可在宿主进程中导入 Python 模块。提供 `sandbox_skill_tools` 必须同时提供 `runtime_services`，且绑定函数的名称和顺序须与声明匹配。可信代码应放在 Worker 无权修改的位置。导入失败时清理模块引用，关闭时由各自的绑定和公共目录回收所加载的模块。

### 显式插件工厂

[`ToolPluginRegistry.discover()`](../../src/agent_org/harness/capabilities/tools/plugins.py) 可从 `agent_org.tools` 入口点发现工厂。`ToolPluginSession.mount()` 通过上下文向工厂提供声明的服务。[插件登记](../../src/agent_org/harness/capabilities/plugins/manager.py)核对插件 ID、常驻工具、按需工具和 Skill 的归属，拒绝重复 ID 和成员冲突。`attach()` 将插件装配到指定 Worker，试算失败时撤销新增内容。调用返回的 `detach` 可解除本次装配。工厂会话由持有方负责关闭，按逆序撤销装配并释放上下文资源。

宿主如何配置可见范围见[插件开关与作用域](tool-usage.md#插件开关与作用域)。默认目录扫描不提供模型侧的 `plugin` 启动工具。
