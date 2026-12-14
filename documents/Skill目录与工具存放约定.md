# Skill 目录与工具存放约定

**Skill 专用目录允许存放可直接运行的 Python 脚本，不允许存放要注册给模型调用的工具实现。**

判断文件放在哪里，先看模型如何调用它。

| 调用方式 | 存放位置 | 示例 |
| --- | --- | --- |
| 模型通过已有的 Shell 工具运行脚本 | Skill 目录下的 `scripts/` | `python scripts/analyze.py report.xlsx` |
| 模型按独立工具名和参数 Schema 调用函数 | 插件的工具目录或独立工具模块 | `read_excel(path="report.xlsx")` |

以 Excel Skill 为例，`SKILL.md` 可以说明如何运行 `scripts/analyze.py`，也可以指导模型使用
已注册的 `read_excel`。读取 Skill 时，宿主不把目录里的脚本注册成模型工具。

## 插件启动工具（首版设计）

模型通过独立的插件工具启动已有插件，通过 `skill` 工具按需读取 Skill 正文。
**首版只支持启动插件**，暂不支持关闭插件、安装插件或设计和创建新插件。

启动插件后，宿主为当前 Worker 做两件事。

- 将插件提供的 Skill 加入可用目录，列出 ID 和简介，正文留到模型调用 `skill` 时再读取。
- 将插件提供且已获授权的工具注册到当前 Worker 的工具作用域，供下一次模型请求使用。

例如，报价 Worker 启动 Office 插件后，可以直接调用已获授权的 `read_excel`。
需要了解报价单制作流程时，再读取对应的 Skill。会议纪要 Worker 的工具和 Skill 目录保持不变。

## 当前实现

独立的插件启动工具尚未实现。当前项目仍支持通过 `tools/<目录>/plugin.json`
同时声明 Skill 正文和配套工具，读取 Skill 时可激活这些工具。现有接入方式见
[工具使用说明](工具使用说明.md#宿主如何扩展工具目录)。
