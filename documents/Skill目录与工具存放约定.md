# 内置工具、Skill 与插件的目录约定

根目录的 `tools/` 存放项目内置工具，`skills/` 存放独立 Skill，`plugins/` 存放功能扩展包。
插件自带的工具和 Skill 随插件保存，无需复制到根目录的 `tools/` 或 `skills/`。

## 目标目录结构

以下是已确定的目录布局，仅列出相关路径。独立 Skill 和插件名称用于举例。
现有文件尚未迁移，接入当前版本时请看[当前实现](#当前实现)。

```text
Agent-org/
│
├── tools/                          # 项目内置工具
│   ├── manifest.json
│   │
│   ├── common/
│   │   ├── skill.py
│   │   ├── plugin.py
│   │   └── view_image.py
│   │
│   ├── filesystem/
│   │   ├── read_file.py
│   │   └── write_file.py
│   │
│   ├── shell/
│   │   └── powershell.py
│   │
│   └── jobs/
│       ├── read_job_output.py
│       ├── write_stdin.py
│       ├── wait_job.py
│       ├── cancel_job.py
│       └── list_jobs.py
│
├── skills/                         # 独立 Skill
│   ├── code-review/
│   │   ├── SKILL.md
│   │   ├── scripts/
│   │   ├── references/
│   │   └── assets/
│   │
│   └── document-writing/
│       └── SKILL.md
│
├── plugins/                        # 功能扩展包
│   ├── office/
│   │   ├── plugin.json
│   │   ├── skills/
│   │   │   ├── excel-analysis/
│   │   │   │   └── SKILL.md
│   │   │   └── word-writing/
│   │   │       └── SKILL.md
│   │   └── tools/
│   │       ├── excel.py
│   │       └── word.py
│   │
│   └── browser/
│       ├── plugin.json
│       ├── skills/
│       └── tools/
│
└── src/
    └── agent_org/
        ├── harness/                # Agent 运行框架
        └── sandbox/                # 沙箱底层实现
```

## 内置工具目录

`tools/manifest.json` 是内置工具清单。工具按功能分组，执行时需要沙箱的工具也遵循同一规则。

| 目录 | 存放内容 |
| --- | --- |
| `tools/common/` | 读取 Skill、启动插件、查看图片等通用工具 |
| `tools/filesystem/` | 文件读写工具 |
| `tools/shell/` | PowerShell 等命令执行工具 |
| `tools/jobs/` | 读取作业输出、提交输入、等待、取消和列举作业的工具 |

例如，`tools/shell/powershell.py` 定义模型调用的命令工具，`src/agent_org/harness/`
负责工具注册和调用调度，`src/agent_org/sandbox/` 实现执行隔离和权限控制。

## 独立 Skill 目录

`tools/common/skill.py` 是读取 Skill 的内置工具。每个独立 Skill 在 `skills/<Skill ID>/` 下
至少包含一份 `SKILL.md`，其余目录按需创建。

| 文件或目录 | 用途 |
| --- | --- |
| `SKILL.md` | 写明名称、简介、适用场景和操作步骤，按需引用同目录下的资源 |
| `scripts/` | 存放模型可通过 Shell 运行的脚本 |
| `references/` | 存放模型按需查阅的规则、接口文档等参考资料 |
| `assets/` | 存放生成交付物时直接使用的模板、图片等素材 |

## 插件目录

每个插件在 `plugins/<插件 ID>/` 下保存自己的 `plugin.json` 清单，
声明插件 ID、名称、简介、所含 Skill 的目录和工具入口。
插件按需设置同级的 `skills/` 和 `tools/`。插件内的每个 Skill 沿用独立 Skill 的目录结构。

例如，Office 插件的分析报告模板可以放在 `plugins/office/skills/excel-analysis/assets/` 下。
多个 Skill 共用的 `read_excel` 工具只需在 `plugins/office/tools/excel.py` 中实现一次。

## 脚本与工具的存放位置

**Skill 目录允许存放可直接运行的脚本，不允许存放要注册给模型调用的工具实现。**
这条规则同时适用于独立 Skill 和插件内的 Skill。

| 调用方式 | 存放位置 | 文件示例 |
| --- | --- | --- |
| 模型通过已有的 Shell 工具运行脚本 | Skill 目录下的 `scripts/` | `skills/code-review/scripts/check.py` |
| 模型调用项目内置工具 | 根目录 `tools/` 下对应的功能目录 | `tools/filesystem/read_file.py` |
| 模型调用插件提供的工具 | `plugins/<插件 ID>/tools/` | `plugins/office/tools/excel.py` |

例如，`excel-analysis/SKILL.md` 可以说明如何在该 Skill 目录下运行
`python scripts/analyze.py report.xlsx`，也可以指导模型使用已注册的 `read_excel`。
读取 Skill 时，宿主不把目录里的脚本注册成模型工具。

## 插件启动工具

模型通过独立的插件工具启动已有插件，通过 `skill` 工具按需读取 Skill 正文。
**首版只支持启动插件**，暂不支持关闭插件、安装插件或设计和创建新插件。

启动插件后，宿主为当前 Worker 做两件事。

- 将插件提供的 Skill 加入可用目录，列出 ID 和简介，正文留到模型调用 `skill` 时再读取。
- 将插件提供且已获授权的工具注册到当前 Worker 的工具作用域，供下一次模型请求使用。

例如，报价 Worker 启动 Office 插件后，可以直接调用已获授权的 `read_excel`。
需要了解报价单制作流程时，再读取对应的 Skill。会议纪要 Worker 的工具和 Skill 目录保持不变。

## 当前实现

当前版本仍使用[常驻工具清单](../tools/common/plugin.json)和[沙箱工具清单](../tools/sandbox/manifest.json)。
文件、命令和作业工具仍集中定义在 [tools/sandbox/tools.py](../tools/sandbox/tools.py)。

当前加载器通过 `tools/<目录>/plugin.json` 读取 Skill 声明及配套工具入口，读取 Skill 时可激活
这些工具。根目录的 `skills/` 和 `plugins/` 尚未接入加载器，独立的插件启动工具也尚未实现。
现有接入方式见[工具使用说明](工具使用说明.md#宿主如何扩展工具目录)。
