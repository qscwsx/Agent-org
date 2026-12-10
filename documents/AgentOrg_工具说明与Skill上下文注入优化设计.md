# AgentOrg 工具说明与 Skill 上下文注入优化设计

- **日期**：2026-12-10
- **实施进度**：第 1、3 项已实施，第 2 项仍为提案。下文的“当前实现”描述设计基线，现行用法见[工具使用说明](工具使用说明.md#skill)。
- **源码基线**：`14c60ebb9a253289f5f9ff0fddc669066891db69`
- **范围**：工具调用通用规则、额外工具说明及示例、已加载 Skill 正文的交付方式。

## 1. 背景与目标

当前 Harness 在每个模型步骤调用 `ToolSnapshot.instructions()`，将工具与 Skill 的说明拼接到首条系统消息的动态部分。正常的 Worker 运行流程还将 `skill_context_delivery` 设为 `True`，使 Skill 正文通过下一轮系统提示词交付，而不是作为原工具调用的结果返回。

这种设计容易将工具自身的说明重复写入系统提示词，并在加载 Skill 或启停相关插件时改变已经发送过的上下文前缀，降低支持前缀缓存的模型服务的缓存复用机会。

本次调整遵循以下原则：

1. 工具自身的功能与调用契约由 API 的 `tools` 字段表达。
2. 默认不额外编写工具调用 Few-shot 示例，不重复注入已有 Schema 能表达的信息。
3. Skill 按需读取，正文通过工具结果交付，不再写入系统提示词。
4. 模型提示词不是权限控制机制；工具调用合法性仍由可信运行时检查。

## 2. 问题一：删除自动注入的工具调用通用规则

### 2.1 当前实现

`ToolSnapshot.instructions()` 始终生成以下内容：

> ## 本轮已启用的工具与 Skill
>
> 仅本轮 API tools 中的工具可调用，历史说明不代表当前授权。

当前工具名称、描述和参数约束已经由模型请求的 `tools` 字段提供。工具适配器在执行时也会检查原请求的工具快照、当前注册状态及调用参数，沙箱进一步落实实际权限。

### 2.2 修改方案

- 删除上述默认注入的通用规则，不再额外维护相同含义的系统提示词，也不要求在每个工具描述中重复这条通用规则。
- 工具调用特有的约束写入对应工具的 `description` 和参数 Schema；例如 `write_file` 应说明覆盖已有文件前需要完整读取，版本冲突后应重新读取。
- 保留工具快照、当前工具状态检查、参数校验和沙箱鉴权。模型即使尝试调用旧工具，也不得绕过撤权机制。

如果仍有沙箱环境、严格模式或 Skill 目录等内容需要组织，可保留必要的分隔标题，但不再把上述通用规则作为自动注入项。

### 2.3 验收条件

- 默认系统提示词不再出现该自动生成的通用规则。
- 当前可用工具仍然通过 API `tools` 正常发布。
- 构造未注册、已停用或参数不合法的工具调用，仍能得到正确拒绝结果。

## 3. 问题二：取消额外工具说明与 Few-shot 的默认注入

### 3.1 当前实现

项目通过 `ToolSpec.instructions`、`with_instructions`、插件清单中的 `tool_instructions` 和 `tool-example` 支持额外工具文档及可校验示例。当前 `ToolSnapshot.instructions()` 会将已发布工具的额外文档写入系统提示词。

现有 10 个内置工具的清单均未配置额外说明文档，因此本次主要是调整通用扩展机制，避免未来新增工具时形成重复维护。

### 3.2 修改方案

以工具定义作为默认且主要的调用说明来源：

| 信息 | 推荐位置 |
| --- | --- |
| 工具用途、适用场景、调用注意事项 | 工具 `description` |
| 参数含义 | 参数 `description` |
| 参数类型、范围、枚举及必填性 | JSON Schema |
| 复杂任务的操作流程 | Skill 正文 |
| 工具依赖及调用合法性 | 运行时注册、校验和执行逻辑 |

- 不再通过 `ToolSnapshot.instructions()` 将每个工具的额外说明和示例自动写入系统提示词。
- 保留现有说明配置接口和示例校验能力，避免立即破坏外部插件兼容性；但配置额外文档不再意味着自动将其提供给模型。需要模型阅读的复杂说明应迁移到工具描述或 Skill。
- 默认不要求 Few-shot。只有实际测试发现特定模型难以正确调用某个复杂工具时，才按需补充有针对性的示例，不恢复全局自动注入。
- 工具依赖检查、Schema 校验和严格参数模式的编码处理仍需保留，不应随说明渲染逻辑一起删除。

### 3.3 验收条件

- 普通工具仅凭函数说明和参数定义即可完成正常调用。
- 为测试工具配置额外说明与 `tool-example` 后，系统提示词不自动包含其正文或示例。
- 原有工具依赖校验、注册冲突检查、参数校验及严格模式处理仍然有效。
- 若已有外部插件依赖额外说明，实施前确认其迁移方式，避免取消注入后遗漏关键操作约束。

## 4. 问题三：Skill 正文改为工具结果交付

### 4.1 当前实现

`AgentLoop` 初始化时设置 `skill_context_delivery = True`。AI 调用 `skill` 读取指定 Skill 后，工具只返回加载确认；完整正文在下一次请求中通过 `ToolSnapshot.instructions()` 插入系统提示词。

`ToolAdapter.read_skill()` 已经存在直接返回渲染后的 Skill 正文的分支，因而不需要重新设计整个 Skill 加载机制。

### 4.2 修改方案

保留现有 Skill 发现、读取、配套工具激活和权限控制逻辑，仅调整正文的交付路径：

```text
AI 调用 skill(query="指定 Skill ID")
    ↓
工具适配器校验 Skill 是否可用并读取正文
    ↓
注册该 Skill 已获授权的配套工具（如果存在）
    ↓
通过原调用对应的 ToolMessage 返回 Skill 完整正文
    ↓
下一轮模型请求携带该工具结果和最新工具快照
```

具体要求：

- 正常 Worker 流程使用 `read_skill()` 直接返回正文的方式，不再只返回加载成功通知。
- 同时移除 `ToolSnapshot.instructions()` 对已加载 Skill 正文的遍历注入。仅切换 `skill_context_delivery` 不足以完成修改，否则正文仍可能被重复写入系统提示词。
- 正文作为原 `skill` 调用对应的工具结果进入正常会话历史，不人为构造新的用户消息。
- 若 Skill 包含参数示例，正文应按实际模型协议及严格参数模式正确渲染；当前直接返回正文的分支需要核对这一点。
- 在会话恢复或上下文压缩时保留 Skill 的可重新获取能力。若正文已经不在当前上下文且仍需使用，可由模型再次调用 `skill` 获取；不通过恢复整段系统提示词的旧注入方式解决。
- Skill 重读不得重复注册已经激活的配套工具。停用 Skill 后，历史正文不得成为继续调用已撤权工具的依据。

### 4.3 验收条件

- 调用 `skill` 后，其工具结果包含完整正文，不再只有加载确认。
- 加载一个纯文档 Skill 前后，在其他状态不变的条件下，系统提示词及 `tools` 定义均保持不变；正文只追加到工具消息中。
- 加载带配套工具的 Skill 后，下一次请求发布获准的新工具，但不改变系统提示词中的已加载正文部分（该部分应已被移除）。
- 重复读取、会话恢复、上下文压缩及 Skill 停用后，行为正确，不发生重复注册或越权调用。

## 5. 本次调整边界

| 现有系统提示词注入项 | 本次决定 |
| --- | --- |
| 工具调用通用规则 | 删除默认注入 |
| 沙箱环境与权限说明 | 保持现状 |
| 严格参数模式说明 | 保持现状 |
| 每个工具的额外说明及示例 | 取消默认注入，保留兼容接口 |
| 可加载的 Skill 目录 | 保持现状 |
| 已加载 Skill 完整正文 | 改为工具结果交付 |

本次不修改沙箱权限说明的更新机制，不改造模型协议，不重新设计工具注册表，不引入新的消息类型，也不调整 Skill 目录的发现策略。

本次优化只能消除这三类内容对系统提示词的注入。沙箱状态、可加载 Skill 目录或 `tools` 定义本身发生变化时，仍可能影响前缀缓存；实际缓存收益及工具调用准确率需要后续测试验证，不能将本次修改等同于完全解决缓存问题。

## 6. 源码定位

- [ToolSnapshot.instructions：当前注入逻辑](https://github.com/qscwsx/Agent-org/blob/14c60eb/src/agent_org/harness/tools/adapter.py#L94-L113)
- [AgentLoop：Skill 交付开关](https://github.com/qscwsx/Agent-org/blob/14c60eb/src/agent_org/harness/agent_loop/loop.py#L93-L97)
- [AgentLoop：每轮工具快照与系统提示词组装](https://github.com/qscwsx/Agent-org/blob/14c60eb/src/agent_org/harness/agent_loop/loop.py#L237-L253)
- [ToolAdapter.read_skill：正文交付分支](https://github.com/qscwsx/Agent-org/blob/14c60eb/src/agent_org/harness/tools/adapter.py#L773-L789)
- [ToolSpec：工具说明与依赖](https://github.com/qscwsx/Agent-org/blob/14c60eb/src/agent_org/harness/tools/contracts.py)
- [工具定义生成与参数 Schema](https://github.com/qscwsx/Agent-org/blob/14c60eb/src/agent_org/harness/tools/schema.py)
- [额外说明和示例渲染](https://github.com/qscwsx/Agent-org/blob/14c60eb/src/agent_org/harness/tools/documentation.py)

以上为依据当前源码形成的设计方案，未修改代码，未运行测试。
