# Agent Note: 沙箱工具只声明业务参数

Status: implemented

## 问题

在 `07e719c` 中，模型只需提供路径和可选的分页参数，工具作者还要声明 `invoke` 和 `auth`，在函数末尾转交凭证。八个内置工具都要重复这一约定，容易漏传或传错。

## 已确定的声明方式

**普通工具可以省略 `@tool`。** 只需业务参数的同步函数沿用[直接注册方式](../../../../documents/subsystems/tool-adapter.md#独立调用)。注册时框架为函数生成 `ToolSpec` 并固定业务参数，发布时按当前扩展生成 Schema，调用时校验参数并执行原函数。函数仍可直接作为普通 Python 函数调用。

派发器使用关键字调用函数，同步接收一次返回值。[入口检查](../../../../src/agent_org/harness/capabilities/tools/decorators.py)因此在装饰或注册时拒绝仅限位置参数、生成器、异步生成器及协程函数。运行时包装器在隐藏内部参数前也检查原始函数，避免包装后的同步入口掩盖无法执行的声明。

**沙箱工具在函数体中选择操作。** `@tool(backend="sandbox")` 声明工具需要沙箱服务。函数签名只包含模型可提供的业务参数。框架在调用时提供绑定本次凭证的沙箱接口，执行工具函数体并返回其业务结果。工具作者无需声明 `invoke` 或传递 `auth`。

以下是简化声明。`read_document` 仅用于展示接口复用。[实际读取工具](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py)还保留 `max_bytes` 和分页约束。使用方法见[声明沙箱工具](../../../../documents/subsystems/tool-usage.md#声明沙箱工具)。

```python
from agent_org.harness.capabilities.tools import tool
from agent_org.sandbox import operations as sandbox


@tool(backend="sandbox")
def read_file(path: str, offset: int = 0) -> dict[str, object]:
    """读取指定文件。"""
    return sandbox.read_file(path, offset=offset)


@tool(backend="sandbox")
def read_document(path: str) -> dict[str, object]:
    """从头读取文档。"""
    return sandbox.read_file(path)
```

两个工具都调用沙箱的读取接口，各自保留原工具名和调用号。仅凭后端声明和函数签名无法推断 `read_document` 应当读取文件，因此放弃用 `...` 占位并按工具名自动转发的方案。框架继续提取 `purpose` 等扩展字段，按函数签名绑定已校验的业务参数和默认值。函数返回后，包装层不得再次派发沙箱操作。

[装饰器](../../../../src/agent_org/harness/capabilities/tools/decorators.py)保留业务函数。[包装层](../../../../src/agent_org/harness/capabilities/tools/builtin/sandbox.py)在执行时用 `ContextVar` 隔离本次入口，并在退出时清除凭证引用、使入口失效。沿用[独立沙箱接入](2026-12-20-sandbox-tool-dependencies.md)和[逐次传递凭证](2026-12-16-tool-adapter-boundary.md)的约束。自定义沙箱工具在执行前无法从字段名推断输入用途，因此诊断副本隐藏其全部业务参数。

## 已确定的名称与 ID 规则

`@tool` 沿用 Python 函数名作为模型调用名，首版不提供 `name` 或 `id` 参数。包装后保留原函数名。[注册系统](../../../../src/agent_org/harness/capabilities/tools/registry.py)负责检查名称和 ID 冲突，不自动改名。

以 `read_file` 为例，[内置清单](../../../../src/agent_org/harness/capabilities/tools/builtin/manifest.json)用 `function_name` 定位函数，维护插件 ID `sandbox.read` 和显示名称“读取文件”。[ToolSpec.from_function](../../../../src/agent_org/harness/capabilities/tools/contracts.py) 用插件 ID 和函数名生成内部工具 ID `sandbox.read.read_file`。模型只用 `read_file` 发起调用。

别名可以在 Python 函数改名后保留原调用名，但会让清单和调用路由需要区分两套名称。采用函数名后，重命名会改变模型调用名和自动生成的工具 ID，需要一起核对清单和引用方。

## 已确定的模型 SDK 边界

`@tool` 的声明与模型厂商和 SDK 无关。装饰器不引入厂商 SDK，也不提供 `sdk`、`provider` 或 `model` 参数。切换模型时复用同一份工具声明。`backend="sandbox"` 只指定工具使用的执行服务。

[模型适配层](../../../../src/agent_org/harness/model/protocol_model.py)负责把工具定义转换为目标协议的请求格式，并把返回的调用还原为统一的 `ToolCall`。当前[工具定义生成器](../../../../src/agent_org/harness/capabilities/tools/schema.py)仍采用 Chat 格式，部分流处理和重试逻辑也依赖 OpenAI SDK。调整这些内部实现可以独立推进。

## 已确定的参数声明规则

本地工具以函数签名为准。参数名和类型取自签名，是否有默认值决定参数能否省略，类型注解决定能否显式传入空值。范围、单位和参数说明用 `Annotated` 写在对应参数旁。首版 `@tool` 不提供 `parameters` 参数，避免同一个字段在两处声明。

以 [read_file](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py) 的 `offset` 为例，`int = 0` 表示省略时从 0 开始，`Annotated` 另行限定偏移不得为负。普通调用显式传入 `null` 会校验失败。使用[严格参数编解码](../../../../src/agent_org/harness/capabilities/tools/strict_codec.py)时，协议层先将该字段的占位 `null` 还原为省略，再按相同规则校验和执行。

[参数生成逻辑](../../../../src/agent_org/harness/capabilities/tools/schema.py)统一从签名提取可用 JSON 表示的默认值。省略参数时 Python 直接采用默认值，调用校验无法检查缺失的字段。因此装配时先用[实际调用的字段校验器](../../../../src/agent_org/harness/capabilities/tools/validation.py)检查该值，失败时拒绝整组注册。具体协议决定是否在 Schema 中发送 `default` 字段。

### 严格模式下区分默认值与空值

当参数允许 `None` 且声明了除 `None` 以外的默认值时，严格模式要求列全字段，模型要使用默认值就须显式填写该值。模型适配层在参数说明中写明默认值和 `null` 的含义，并将示例中省略的字段补为实际默认值。解码时保留显式传入的 `null`，不得将它替换为默认值。`@tool` 无需增加协议参数。

以示意签名 `search(limit: int | None = 10)` 为例，假设该工具约定 `None` 表示不限制条数。模型适配层从签名取得默认值 10，从工具作者的说明取得“不限制条数”的业务含义。

| 调用意图 | 普通模式参数 | 严格模式参数 | 函数收到的值 |
| --- | --- | --- | --- |
| 使用默认条数 | `{}` | `{"limit": 10}` | `10` |
| 不限制条数 | `{"limit": null}` | `{"limit": null}` | `None` |
| 指定条数 | `{"limit": 5}` | `{"limit": 5}` | `5` |

将省略的 `limit` 也编码成 `null` 会丢失调用意图。[严格模式提示](../../../../src/agent_org/harness/capabilities/tools/presentation.py)和[示例转换](../../../../src/agent_org/harness/capabilities/tools/documentation.py)已按字段区分这两种情况。对 `offset: int = 0` 这类不接受空值的可选参数，仍沿用上面的占位规则。验证见[默认值回归](../../../../tests/test_tool_defaults.py)。

## 已确定的宿主配置生效时机

1. **定义函数时**，`@tool` 只保存声明信息。对依赖宿主配置的注解和说明，延后求值，避免在导入模块时固定上限或生成最终 Schema。
2. **装配工具时**，每个 Host 按自己的配置生成工具定义。模型可见的参数说明、范围和本地校验使用同一份配置。不同 Host 可以复用原始函数，但不能共用已经固定了某个 Host 配置的 Schema。
3. **执行工具时**，框架才绑定本次调用的沙箱入口、调用号和凭证。

仅在能力管理器初始化时缓存会遗漏 Worker 动态注册的工具。公共目录、动态注册和独立适配器统一在[注册入口](../../../../src/agent_org/harness/capabilities/tools/registry.py)为每次登记[固定本地业务字段](../../../../src/agent_org/harness/capabilities/tools/schema.py)。原始定义保留注册归属，参数约束随该登记的发布函数保存，每次添加输入扩展时只调整副本。两次注册同一函数或 `ToolSpec` 可以使用不同配置。[隔离测试](../../../../tests/test_tool_decorator.py)核对两个 Host 的上限分别保持为 100 和 101，重新登记时读取新配置，旧快照保持原值。

## 已确定的工具依赖边界

`@tool` 不提供 `requires_tools` 或其他要求同时发布某个工具的参数。工具可以声明需要沙箱等执行服务。工具检索和分步选择交给上层处理，详见[不新增工具间强制依赖的决定](../../rejected/architecture/2026-12-21-tool-to-tool-dependencies.md)。

## 校验职责

缺少函数描述仍可注册。警告和创建工具的 Skill 检查另见[工具创建时的描述检查与警告](../../proposed/process/2026-12-21-tool-authoring-checks.md)。

[注册系统](../../../../src/agent_org/harness/capabilities/tools/registry.py)在登记时核对冲突，[工具快照](../../../../src/agent_org/harness/capabilities/tools/snapshot.py)在发布时检查保留字段冲突和已有依赖声明，[工具调用校验](../../../../src/agent_org/harness/capabilities/tools/validation.py)按本次发布的参数规则检查实际输入。这些检查依赖注册范围、当前工具集合或具体调用，定义函数时尚无完整信息。

## 后端声明的边界

`backend="sandbox"` 表示工具需要沙箱服务。工具声明不指定操作系统、解释器或会话，也不授予权限。由 Host 检测运行平台并加载适用实现是后续方案。具体后端的安装、选择及切换另行讨论。

[沙箱操作接口](../../../../src/agent_org/sandbox/operations.py)按实际动作声明权限类别。单独在函数包装器内计数会被扩展重复转发绕过，因此由[单次派发入口](../../../../src/agent_org/harness/sandbox_tools.py)在第一次访问沙箱前占用本次调用的操作机会。输入扩展和工具变换共用该入口，同批其他调用各自独立。首个动作可能已执行，不能自动重试。多次操作的调用号、读取确认和部分失败恢复留在[组合操作议题](../../proposed/architecture/2026-12-21-sandbox-operation-interfaces.md#复用接口与组合操作的差别)。

## 业务回执与操作回执

`e332bdd` 在工具函数加工结果前保存了沙箱输出。过滤后的结果无法匹配送达摘要，暂停甚至正常完成后重启都可能把已隐藏的输出补发给模型。两个派发入口现在都在工具和扩展返回后提交业务回执。沙箱保留执行证据，[投递台账](../../../../src/agent_org/harness/sandbox_delivery.py)按业务摘要确认送达。只有业务结果与原操作结果一致时，才按原操作确认文件和作业页或附加状态。无法验证业务结果的旧记录只能用于核对状态。回归见[暂停与恢复用例](../../../../tests/test_sandbox_harness.py)。

## 验证

- 与 `07e719c` 在独立进程中对照八个工具的 ID 和模型定义。分别开关静默超时和用途扩展，四种组合下迁移前后的定义一致。独立调用没有加载 Host、WorkerRuntime 或 AgentLoop。
- [装饰器用例](../../../../tests/test_tool_decorator.py)覆盖异名工具共用接口、原函数加工结果、缺失和错代凭证、同号并发、入口销毁、挂载后新增工具、旧台账和三个模型协议。常规调用与严格示例的默认值、空值和零值见[参数回归](../../../../tests/test_tool_defaults.py)。
- [宿主隔离用例](../../../../tests/test_internal_tools.py)核对文件读取、命令超时和等待期限。[Windows 实机用例](../../../../tests/test_sandbox_manager.py)用自定义工具读取并确认原文，再按动态路径执行两次同批写入，第二次返回 `STALE_VERSION`。
- 实施前后各运行三次[固定报价回放](../../../../tests/test_sandbox_harness.py)。每次完成任务，四个动作中三个首次参数合法，纠错一次，无重复启动，发出六次请求，共 47,027 字节，其中上下文 7,655 字节。耗时中位数分别为 0.500 秒和 0.487 秒，仅反映离线固定样本。
