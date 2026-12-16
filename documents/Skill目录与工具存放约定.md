# 内置工具、Skill 与插件的目录约定

项目维护者和用户统一在 [Harness 能力管理层](../src/agent_org/harness/capabilities/) 下添加扩展。
独立技能放在 `skills/`，插件放在 `plugins/`。插件的工具和 Skill 随插件保存。

## 目标目录结构

下图省略初始化文件和测试。尖括号表示开发者创建的目录，加载范围见[当前实现](#当前实现)。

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
    │       │   │   ├── skills/
    │       │   │   └── tools/
    │       │   ├── loader.py                # 解析目录插件清单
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
    │           ├── loading.py               # 公共工具目录与旧目录兼容
    │           └── ...
    └── sandbox/                         # Windows 沙箱底层实现
```

## 内置工具目录

[内置清单](../src/agent_org/harness/capabilities/tools/builtin/manifest.json)中每一项对应一个工具。
`module` 是相对于 `agent_org.harness.capabilities.tools.builtin` 的模块名，`function_name` 是入口函数名。
例如 `shell.powershell` 对应 [shell/powershell.py](../src/agent_org/harness/capabilities/tools/builtin/shell/powershell.py)。
清单沿用原有开关 ID，已有的 `builtin.skills` 和 `sandbox.powershell` 等配置继续有效。

工具按功能分组。通用工具放在 `common/`，文件读写、命令执行和作业管理分别放在
`filesystem/`、`shell/` 和 `jobs/`。需要沙箱的工具仍由宿主按 Worker 绑定，
实际执行和权限控制由 [sandbox/](../src/agent_org/sandbox/) 负责。

## 独立 Skill 目录

每个 Skill 在 [skills/](../src/agent_org/harness/capabilities/skills/) 下占一个子目录。
例如创建 `skills/code-review/SKILL.md`，内容可以写成下面这样。

```markdown
---
name: code-review
description: 审查代码变更时核对行为差异、风险和回归测试。
---
先阅读变更，再核对对应测试。按影响程度列出发现的问题。
```

启动宿主时，[技能加载器](../src/agent_org/harness/capabilities/skills/loader.py)
读取文件开头可选的单行 `name` 和 `description` 字段。省略名称时使用目录名。
未写元数据时，首行一级标题可作为简介，缺少简介时使用技能名。目录中的完整名称必须唯一。
模型用 `{"name":"code-review"}` 读取。工具结果包含真实文件位置、基础目录和正文。

| 文件或目录 | 用途 |
| --- | --- |
| `SKILL.md` | 写明名称、简介、适用场景和操作步骤，按需引用同目录下的资源 |
| `scripts/` | 存放模型可通过 Shell 运行的脚本 |
| `references/` | 存放模型按需查阅的规则、接口文档等参考资料 |
| `assets/` | 存放生成交付物时直接使用的模板、图片等素材 |

## 插件目录

每个插件在 [plugins/](../src/agent_org/harness/capabilities/plugins/) 下占一个子目录。
以下为 Office 插件的示例结构。

```text
office/
├── plugin.json
├── skills/
│   ├── excel-analysis/
│   │   ├── SKILL.md
│   │   ├── scripts/
│   │   ├── references/
│   │   └── assets/
│   └── word-writing/
│       └── SKILL.md
└── tools/
    ├── excel.py
    └── word.py
```

插件的清单放在插件根目录。插件按需设置同级的 `skills/` 和 `tools/`。
多个 Skill 共用的 `read_excel` 工具只需在 `office/tools/excel.py` 中实现一次。

`office/plugin.json` 的最小示例如下。

```json
{
  "id": "office",
  "name": "Office",
  "description": "提供表格分析和文档编写流程。"
}
```

插件内的技能按 `<插件 ID>/<技能名>` 发布。例如模型用
`{"name":"office/excel-analysis"}` 读取插件的表格分析流程。
宿主通过 `host.open_worker("纪要", plugins={"office": False})` 禁用该插件后，
此 Worker 的目录和读取入口都不提供它的技能。

## 脚本与工具的存放位置

**Skill 目录允许存放可直接运行的脚本，不允许存放要注册给模型调用的工具实现。**
例如，`excel-analysis/SKILL.md` 可以说明如何在该目录下运行
`python scripts/analyze.py report.xlsx`，也可以指导模型使用已注册的 `read_excel`。
自定义工具随插件存放，根目录不单设 `tools/`。

## 当前实现

宿主从 Harness 包内清单加载 10 个工具。默认可见 `skill` 和 `view_image`，
其余 8 个工具需要有效的沙箱绑定。宿主仍可通过注册接口或显式传入 `skills_directory`
加载旧版 Skill 和配套工具，参见[工具使用说明](工具使用说明.md#宿主如何扩展工具目录)。

默认启动时扫描 `skills/*/SKILL.md` 和 `plugins/*/plugin.json`，再发现每个插件的
`skills/*/SKILL.md`。新增技能或更新名称和简介后需要重启宿主。重复读取会重新获取正文。
显式指定旧版目录或常驻函数列表时沿用原有装配方式。默认扫描不会导入插件工具或执行脚本。
独立的 `plugin` 启动工具仍属[能力管理设计](能力管理与Worker授权架构.md)。

## 插件启动工具

按目标设计，模型通过 `skill` 读取获准的正文，通过 `plugin` 启动已有插件。
首版只支持启动，暂不提供关闭、安装或创建插件的操作。
读取 Skill 正文无需启动插件。启动插件后，获准的工具从当前 Worker 的下一次模型请求起可用，
其他 Worker 的目录和工具保持不变。
