# 内置工具、Skill 与插件的目录约定

内置能力随 [Harness 源码](../src/agent_org/harness/) 发布，外置扩展由项目维护者单独添加。
插件自带的工具和 Skill 随插件保存，独立 Skill 和插件 Skill 使用同一种资源布局。

## 目标目录结构

下面列出仓库实际目录，省略包初始化文件和测试。四个 Skill 与插件资源目录目前为空，
用 `.gitkeep` 保留。加载支持范围见[当前实现](#当前实现)。

```text
Agent-org/
├── skills/                              # 外置独立 Skill
├── plugins/                             # 外置插件
└── src/agent_org/
    ├── harness/
    │   └── capabilities/                    # 能力管理层
    │       ├── manager.py                   # 宿主统一入口
    │       ├── mcp/
    │       │   ├── client.py                # Worker 的 MCP 连接
    │       │   └── remote_tools.py          # 远端工具映射
    │       ├── skills/
    │       │   ├── builtin/                 # 内置独立 Skill
    │       │   └── manager.py               # Worker 的 Skill 读取与激活
    │       ├── plugins/
    │       │   ├── builtin/                 # 内置插件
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

内置 Skill 放在 [harness/capabilities/skills/builtin/](../src/agent_org/harness/capabilities/skills/builtin/)，
外置 Skill 放在根目录的 [skills/](../skills/)。每个 Skill 占一个以 ID 命名的子目录，
至少包含 `SKILL.md`。例如外置 Skill 的入口可以是 `skills/code-review/SKILL.md`。

| 文件或目录 | 用途 |
| --- | --- |
| `SKILL.md` | 写明名称、简介、适用场景和操作步骤，按需引用同目录下的资源 |
| `scripts/` | 存放模型可通过 Shell 运行的脚本 |
| `references/` | 存放模型按需查阅的规则、接口文档等参考资料 |
| `assets/` | 存放生成交付物时直接使用的模板、图片等素材 |

## 插件目录

内置插件放在 [harness/capabilities/plugins/builtin/](../src/agent_org/harness/capabilities/plugins/builtin/)，
外置插件放在根目录的 [plugins/](../plugins/)。两类插件均按以下约定组织，以 Office 为例。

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

## 脚本与工具的存放位置

**Skill 目录允许存放可直接运行的脚本，不允许存放要注册给模型调用的工具实现。**
例如，`excel-analysis/SKILL.md` 可以说明如何在该目录下运行
`python scripts/analyze.py report.xlsx`，也可以指导模型使用已注册的 `read_excel`。
外置工具通过插件提供，根目录不再单设 `tools/`。

## 当前实现

宿主从 Harness 包内清单加载 10 个工具。默认可见 `skill` 和 `view_image`，
其余 8 个工具需要有效的沙箱绑定。宿主仍可通过注册接口或显式传入 `skills_directory`
加载旧版 Skill 和配套工具，参见[工具使用说明](工具使用说明.md#宿主如何扩展工具目录)。

四个内外置扩展目录已建立。自动发现 `SKILL.md`、加载新版插件包和独立的 `plugin` 工具
仍属[能力管理设计](能力管理与Worker授权架构.md)，仅放入文件不会启动插件。

## 插件启动工具

按目标设计，模型通过 `skill` 读取获准的正文，通过 `plugin` 启动已有插件。
首版只支持启动，暂不提供关闭、安装或创建插件的操作。
读取 Skill 正文无需启动插件。启动插件后，获准的工具从当前 Worker 的下一次模型请求起可用，
其他 Worker 的目录和工具保持不变。
