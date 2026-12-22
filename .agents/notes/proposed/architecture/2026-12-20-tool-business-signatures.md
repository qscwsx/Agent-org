# Agent Note: 沙箱工具只声明业务参数

Status: proposed

## 问题

以 [read_file](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py) 为例，模型只需提供路径和可选的分页参数，工具作者还要声明 `invoke` 和 `auth`，在函数末尾转交凭证。每个工具都要重复这一约定，容易漏传或传错。

## 已确定的声明方式

**普通工具可以省略 `@tool`。** 只需业务参数的同步函数沿用[直接注册方式](../../../../documents/subsystems/tool-adapter.md#独立调用)。注册时框架为函数生成 `ToolSpec`，发布时从函数签名生成 Schema，调用时校验参数并执行原函数。函数仍可直接作为普通 Python 函数调用。

**沙箱工具在函数体中选择操作。** `@tool(backend="sandbox")` 声明工具需要沙箱服务。函数签名只包含模型可提供的业务参数。框架在调用时提供绑定本次凭证的沙箱接口，执行工具函数体并返回其业务结果。工具作者无需声明 `invoke` 或传递 `auth`。

以下是接口示意，装饰器和操作接口尚未实施。`sandbox` 表示仅在本次调用期间有效的接口，具体提供方式待实现时确定。`read_document` 仅用于展示接口复用。示例省略了 `max_bytes` 和字段约束，迁移须保留[现有分页接口](../../../../documents/subsystems/windows-sandbox.md#沙箱工具与权限操作)。

```python
@tool(backend="sandbox")
def read_file(path: str, offset: int = 0):
    """读取指定文件。"""
    return sandbox.read_file(path, offset=offset)


@tool(backend="sandbox")
def read_document(path: str):
    """从头读取文档。"""
    return sandbox.read_file(path)
```

两个工具都调用沙箱的读取接口，各自保留原工具名和调用号。仅凭后端声明和函数签名无法推断 `read_document` 应当读取文件，因此放弃用 `...` 占位并按工具名自动转发的方案。框架继续提取 `purpose` 等扩展字段，按函数签名绑定已校验的业务参数和默认值。函数返回后，包装层不得再次派发沙箱操作。

[工具直接使用沙箱接口](../../implemented/architecture/2026-12-20-sandbox-tool-dependencies.md)解决如何脱离 Worker 取得调用入口。本议题另行处理业务函数签名和包装层的分工，沿用[逐次传递凭证](../../implemented/architecture/2026-12-16-tool-adapter-boundary.md)的约束。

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

当前[参数生成逻辑](../../../../src/agent_org/harness/capabilities/tools/schema.py)仅为带 `Annotated` 的可选参数写入 `default`。迁移时统一从签名提取可用 JSON 表示的默认值。具体协议决定是否在 Schema 中发送 `default` 字段。业务调用省略参数时，执行仍采用函数声明的默认值。

### 严格模式下区分默认值与空值

当参数允许 `None` 且声明了除 `None` 以外的默认值时，严格模式要求列全字段，模型要使用默认值就须显式填写该值。模型适配层在参数说明中写明默认值和 `null` 的含义，并将示例中省略的字段补为实际默认值。解码时保留显式传入的 `null`，不得将它替换为默认值。`@tool` 无需增加协议参数。

以示意签名 `search(limit: int | None = 10)` 为例，假设该工具约定 `None` 表示不限制条数。模型适配层从签名取得默认值 10，从工具作者的说明取得“不限制条数”的业务含义。

| 调用意图 | 普通模式参数 | 严格模式参数 | 函数收到的值 |
| --- | --- | --- | --- |
| 使用默认条数 | `{}` | `{"limit": 10}` | `10` |
| 不限制条数 | `{"limit": null}` | `{"limit": null}` | `None` |
| 指定条数 | `{"limit": 5}` | `{"limit": 5}` | `5` |

当前[严格模式提示](../../../../src/agent_org/harness/capabilities/tools/presentation.py)将未使用的可选字段统一说明为填 `null`，[示例转换](../../../../src/agent_org/harness/capabilities/tools/documentation.py)也会把省略的 `limit` 编码成 `null`。此时解码器无法恢复调用意图。实施时须同步调整字段说明、通用提示和示例编码。对 `offset: int = 0` 这类不接受空值的可选参数，仍沿用上面的占位规则。

## 已确定的宿主配置生效时机

1. **定义函数时**，`@tool` 只保存声明信息。对依赖宿主配置的注解和说明，延后求值，避免在导入模块时固定上限或生成最终 Schema。
2. **装配工具时**，每个 Host 按自己的配置生成工具定义。模型可见的参数说明、范围和本地校验使用同一份配置。不同 Host 可以复用原始函数，但不能共用已经固定了某个 Host 配置的 Schema。
3. **执行工具时**，框架才绑定本次调用的沙箱入口、调用号和凭证。

[现有缓存](../../../../src/agent_org/harness/capabilities/tools/schema.py)以函数对象为键。[内置工具装配](../../../../src/agent_org/harness/capabilities/tools/builtin/__init__.py)为每个宿主分别包装沙箱工具，再由[能力管理器](../../../../src/agent_org/harness/capabilities/manager.py)缓存定义。迁移时若所有 Host 复用装饰时生成的同一个包装函数，后装配的 Host 可能沿用前一个 Host 的上限。

## 已确定的工具依赖边界

`@tool` 不提供 `requires_tools` 或其他要求同时发布某个工具的参数。工具可以声明需要沙箱等执行服务。工具检索和分步选择交给上层处理，详见[不新增工具间强制依赖的决定](../../rejected/architecture/2026-12-21-tool-to-tool-dependencies.md)。

## 校验职责建议

缺少函数描述仍可注册。警告和创建工具的 Skill 检查另见[工具创建时的描述检查与警告](../process/2026-12-21-tool-authoring-checks.md)。

建议复用现有校验入口。[注册系统](../../../../src/agent_org/harness/capabilities/tools/registry.py)在登记时核对冲突，[工具快照](../../../../src/agent_org/harness/capabilities/tools/snapshot.py)在发布时检查保留字段冲突和已有依赖声明，[工具调用校验](../../../../src/agent_org/harness/capabilities/tools/validation.py)按本次发布的参数规则检查实际输入。这些检查依赖注册范围、当前工具集合或具体调用，定义函数时尚无完整信息。

## 后端声明的边界

`backend="sandbox"` 表示工具需要沙箱服务。工具声明不指定操作系统、解释器或会话，也不授予权限。由 Host 检测运行平台并加载适用实现是后续方案。具体后端的安装、选择及切换另行讨论。

上述写法依赖[沙箱操作接口迁移](2026-12-21-sandbox-operation-interfaces.md)，沙箱按实际操作鉴权。多个工具复用同一接口的方式已经确定。一个工具连续执行多次操作时的调用号、读取确认和部分失败恢复，仍按[组合操作议题](2026-12-21-sandbox-operation-interfaces.md#复用接口与组合操作的差别)讨论。

## 风险与验收

1. 核对业务函数签名和源码，确保没有 `invoke`、`auth` 或手动转交凭证的逻辑。保留原有参数约束、默认值、说明及模型可见 Schema。
2. 同一工具并发服务两个调用方，即使调用号相同，也只能使用各自的入口和凭证。禁止在注册时捕获会话凭证，普通工具不得收到沙箱凭证。
3. 缺少或误用凭证时仍由沙箱给出结果。模型伪造的内部参数不能覆盖可信输入。保留写入条件、作业编号转换和结果配对，确保一次业务调用只执行一次。
4. 用同一组输入比对八个沙箱工具迁移前后交给后端的参数及回执。省略 `offset` 时，`read_file` 使用默认值 `0`。同批 `write_file` 准备和执行使用同一路径，普通工具返回的字典不会触发后端调用。
5. 核对包装前后的函数名、模型调用名、工具 ID 和插件开关保持一致。两个不同定义在同一作用域内发生名称或 ID 冲突时，注册失败并保留原定义。
6. 参照[三协议模拟测试](../../../../tests/test_shared_tools.py)，将同一个装饰后的工具分别用于 Chat Completions、Responses 和 Anthropic Messages，核对业务字段、调用参数和原调用号对应的结果。
7. 对照普通类型和带 `Annotated` 的同类型参数，核对相同的默认值均能提取。省略 `offset` 和严格模式下的占位值均得到 0，普通调用中的空值和负偏移仍在执行前被拒绝。
8. 直接注册未加装饰器的普通函数，核对工具调用与直接调用的业务结果一致。工具调用缺少必填参数时，在进入函数体前返回校验错误。
9. 分别调用示例中的两个工具，核对每次只执行对应函数体一次、只调用沙箱读取接口一次，回执按原调用号配对。让测试工具加工读取结果，确认调用方收到函数返回的结果。
10. 保留[宿主配置隔离测试](../../../../tests/test_internal_tools.py) `test_builtin_limits_per_host`。同一进程的两个 Host 复用同一模块，分别核对文件读取、命令超时和作业等待上限。将读取上限分别设为 1,048,576 和 1,048,577 字节时，后一个 Host 的本地参数校验应接受 1,048,577，前一个应拒绝，二者发布的 Schema 与各自的校验结果一致。
11. 对照[默认值与空值示例](#严格模式下区分默认值与空值)，核对普通模式和严格模式下函数收到的值一致。额外验证显式传入的 `0` 不会被默认值覆盖，并检查模型收到的参数说明、通用提示和示例相互一致。
