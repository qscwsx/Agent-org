# Skill 目录与工具存放约定

**Skill 专用目录允许存放可直接运行的 Python 脚本，不允许存放要注册给模型调用的工具实现。**

判断文件放在哪里，先看模型如何调用它。

| 调用方式 | 存放位置 | 示例 |
| --- | --- | --- |
| 模型通过已有的 Shell 工具运行脚本 | Skill 目录下的 `scripts/` | `python scripts/analyze.py report.xlsx` |
| 模型按独立工具名和参数 Schema 调用函数 | 插件的工具目录或独立工具模块 | `read_excel(path="report.xlsx")` |

以 Excel Skill 为例，`SKILL.md` 可以说明如何运行 `scripts/analyze.py`，也可以指导模型使用
已注册的 `read_excel`。读取 Skill 时，宿主不把目录里的脚本注册成模型工具。

## 当前实现

以上是 Skill 专用目录的设计约定。当前项目仍支持通过 `tools/<目录>/plugin.json`
同时声明 Skill 正文和配套工具，读取 Skill 时可激活这些工具。现有接入方式见
[工具使用说明](工具使用说明.md#宿主如何扩展工具目录)。
