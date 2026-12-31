# 工具使用说明

宿主通过[公共目录](skills-and-plugins.md#加载方式)和 Worker 私有定义提供工具。这里说明如何编写工具描述、控制可见范围和接入批次处理器。调用顺序、失败行为和完整的直接调用示例见[工具适配器](tool-adapter.md)。

## 模型如何收到工具说明

每次请求前，[AgentLoop](../../src/agent_org/harness/agent_loop/loop.py) 取得本步的[WorkerSnapshot](../../src/agent_org/harness/tool_scope.py)。`snapshot.model_tools()` 给出模型接口的工具定义，`snapshot.schemas()` 给出本地校验用的 Schema。`strict_tools` 控制说明和示例的严格格式。[通用 ProtocolModel](../../src/agent_org/harness/model/protocol_model.py) 不会自动启用严格传输。核对参数时要使用发起请求时的快照和协议模式。

本地工具按公开参数逐项解析输入注解。只在 `TYPE_CHECKING` 中导入的返回类型不影响输入约束。输入注解本身无法解析时，`INVALID_TOOL_ANNOTATION` 指出工具和参数。

注册时会从函数签名提取可序列化的默认值，并按显式传参的字段规则校验。默认值不满足类型、枚举或范围等约束时，注册失败，`INVALID_TOOL_DEFAULT` 指出工具、参数和违反的约束。同批其他工具不会部分注册。进程内专用的不可序列化标记不写入 Schema。

[严格参数编解码](../../src/agent_org/harness/capabilities/tools/strict_codec.py)要求列全字段。对 `limit: int | None = 10`，使用默认值时填 `10`，显式的 `null` 传给函数为 `None`。对 `offset: int = 0`，严格格式的占位 `null` 解码为省略，普通调用传入 `null` 则校验失败。[参数示例测试](../../tests/test_tool_defaults.py)

工具定义随 API 的 `tools` 字段发送。工具的 `description` 说明用途、适用时机、限制和返回值，参数的 `description` 说明格式、单位和默认值。系统提示词按会话配置列出沙箱环境与权限、严格参数模式说明，以及可加载 Skill 的 ID 和简介。Skill 目录独立于本步工具名筛选，沙箱权限说明则根据本步可见工具生成。工具确需补充说明时，可填写 `ToolSpec.instructions`，该工具可见时其说明和渲染后的 `tool-example` 示例会进入系统提示词。仓库自带的常驻工具和沙箱工具均未填写此字段。例如，PowerShell 的审批要求来自沙箱，命令和超时参数的用法随工具定义发送。[Schema 生成](../../src/agent_org/harness/capabilities/tools/schema.py) · [提示词组装](../../src/agent_org/harness/tool_scope.py) · [沙箱环境说明](../../src/agent_org/sandbox/manager.py)

## Worker 的本地工具

使用默认[内置清单](../../src/agent_org/harness/capabilities/tools/builtin/manifest.json)时，Worker 默认发布 `skill`、`view_image` 和八个沙箱工具，无需配置 MCP 服务。宿主可用 `state.configure_plugins` 单独启停 `builtin.skills` 或 `builtin.view_image`。

`AgentLoop` 初始化时为当前 Worker 安装 `PurposeExtension` 并冻结扩展列表。它跳过带 `loads_skills` 标记的内置 `skill`，给其他工具（包括 MCP 代理）添加必填顶层字段 `purpose`。用一句简短中文说明本次调用目的，避免预先声称结果。校验要求字符串至少包含一个非空白字符，缺失或空白会返回 `INVALID_TOOL_PURPOSE`。同批调用依照同一快照中各自的 Schema 校验。宿主直接使用刚创建的 Worker 时，默认尚未安装该扩展，传参以本步快照为准。[用途字段](../../src/agent_org/harness/capabilities/tools/presentation.py) · [混合批次用例](../../tests/test_internal_tools.py)

### skill

用户点名或任务明显匹配某项技能时，先用 `skill(name)` 加载完整指引。普通和严格模式都只接受一个必填、非空白的字符串 `name`，例如 `{"name":"quote"}` 或 `{"name":"office/quote"}`。名称须与提示词中的完整 ID 一致，大小写和首尾空格均参与匹配。新调用携带 `query` 或 `purpose` 会返回 `INVALID_TOOL_ARGUMENTS`，仅[恢复旧记录](../../src/agent_org/harness/session.py)时兼容 `query`。宿主通过 `state.get_skill_descriptions()` 查询目录，模型侧没有列举入口。[Skill 入口](../../src/agent_org/harness/capabilities/tools/builtin/common/skill.py)

文件型技能读取成功后，`<skill_resources>` 给出正文文件的真实绝对路径和基础目录，`<skill_instructions>` 包含完整正文。脚本、参考资料和模板的相对路径以该基础目录为准。内存注册的 Skill 没有文件路径，只返回正文。宿主直接调用 `state.read_skill('quote')` 默认也只返回正文，加上 `include_location=True` 可取得文件型技能的资源位置。返回路径不会改变文件或命令权限。

读取成功后，正文通过带原调用 ID 的 `ToolMessage` 返回，示例按当前模型的参数格式渲染。读取纯文档 Skill 不改变系统提示词和工具定义。压缩后需要正文时可再次读取。[配套工具与激活](skills-and-plugins.md#配套工具与激活)说明工具发布时点、重读和失败回滚。[目录与路径用例](../../tests/test_skill_catalog.py) · [交付与重读用例](../../tests/test_skill_delivery.py) · [Worker 续聊与重启](worker.md#开始和继续一段对话)

### Windows 沙箱工具

[八个沙箱工具](windows-sandbox.md#沙箱工具与权限操作)按开关和本步选择发布。执行时需要[工作区绑定](windows-sandbox.md#建立绑定)和[本次调用的凭证](tool-adapter.md#传递调用凭证)。可见工具仍可能被后端拒绝，例如只读绑定的 `write_file` 返回 `PERMISSION_DENIED`。文件工具与脚本权限分别受[操作策略和 Windows 权限](windows-sandbox.md#权限与审批)约束。

`read_file` 用字节偏移 `next_offset` 续读，`read_job_output` 用字符游标 `next_cursor` 续读。省略作业游标时，Harness 从[已确认连续送达的位置](background-jobs.md#工具快照与短编号)继续。

### view_image

[截图工具](../../src/agent_org/harness/capabilities/tools/builtin/common/view_image.py)接收运行目录、图片输入开关和可选的读取接口。Worker 按本次发布的函数定义选择读取接口，挂载沙箱之前和之后注册的截图工具都走受控读取。同名替换后，旧快照失效，新工具按自己的定义取得入口。独立调用方可以使用 `bind_view_image(ScreenshotSource(root, True))` 创建工具，`root` 是包含 `screenshots/` 的运行目录。需要受控读取时，显式提供 `reader=session.read_image_bytes` 并传入本次凭证，或将该工具的定义纳入[独立沙箱绑定](tool-adapter.md#直接接入沙箱)。绑定提供的读取接口优先，读取被拒时不会回退到本地。

`view_image` 读取本次运行已保存的截图。模型调用示例为 `{"path":"/workspace/evidence/screenshots/page.png","purpose":"核对页面截图"}`。使用该前缀下的单个文件名，不接受宿主绝对路径或子目录。支持 PNG/JPEG，[默认限制](../../src/agent_org/harness/configuration.py)为文件小于 5,000,000 字节，宽高各不超过 6000 像素。[工具实现](../../src/agent_org/harness/capabilities/tools/builtin/common/view_image.py) · [路径检查](../../src/agent_org/harness/model/browser_paths.py)

未绑定运行目录返回 `IMAGE_CONTEXT_NOT_BOUND`，模型未启用截图输入返回 `IMAGE_INPUT_UNAVAILABLE`。路径越界、文件缺失、权限不足或图片损坏时，分别检查 `INVALID_IMAGE_PATH`、`IMAGE_NOT_FOUND`、`IMAGE_READ_DENIED` 或 `IMAGE_INVALID_OR_TOO_LARGE`。

成功时工具回执只保存截图引用。启用截图输入的模型在组装请求时重新读取并编码图片，不把 Base64 写入历史。绑定 Windows 沙箱后，工具校验和实际投递都通过会话的截图读取入口执行，均受 `fs.read` 控制。若投递时文件已失效或无权读取，请求中会附上未能发送截图的文字提示。[模型截图投递](../../src/agent_org/harness/model/screenshot_inputs.py)

## 插件开关与作用域

宿主用 `state = host.open_worker('quote-1')` 取得 Worker 运行时。不同 Worker 即使注册同名工具也不能共用快照。未指定插件开关时，按成员的逐工具配置计算，未配置的成员默认启用。

| 操作 | 生效范围 |
| --- | --- |
| `state.configure_plugins({'office': False})` | 替换本 Worker 的插件配置，保留旧版逐工具配置。停用 `office` 后，`office/quote` 从目录隐藏，按完整 ID 读取也会被拒绝。 |
| `state.configure_tools({'echo': False})` | 仅替换旧版逐工具配置，显式插件配置优先。多工具插件或 Skill 的配套工具须整组启停。 |
| `state.configure_plugins({}, legacy_tools={})` | 同时清空两种开关配置。 |
| `state.restrict_tools(allowed)` | 按工具名收紧本 Worker 的范围，重复调用取交集，后续注册和刷新也受限。 |
| `host.tools.snapshot(state=state, selection=names)` | 仅在本步选择可见工具。回合中发布新快照会切换当前步骤。 |
| `state.validate_catalog()` | 试算目录、依赖和说明，保留已发出的模型步骤。配置开关时试算失败会回滚。 |

配置时先检查成员完整性并试算目录和说明。配置提交后，仅为启用状态改变的工具更新调用资格。停用显式目录中声明了 `before_disable` 的常驻工具时，会调用当前 Worker 的停用检查，已准入调用可以结算。公共目录插件的停用检查由宿主在卸载时执行。显式卸载或收紧范围还会检查在途调用，繁忙时可能报 `PLUGIN_BUSY`。长期范围须保留常驻成员的完整性，单步选择可以只发布部分成员。`selection=None` 选取全部可用工具，空集合不发布工具。

停用 `builtin.skills` 只关闭模型的技能加载入口，目录仍可出现在提示词中，已激活的配套工具也不会因此撤销。开关本身不激活 Skill。宿主通过 `state.read_skill('tax')` 显式加载技能。带绑定的目录插件只在成功读取后向下一步提供[配套工具](skills-and-plugins.md#目录插件与工具绑定)。[插件选择](../../src/agent_org/harness/worker_plugins.py) · [作用域用例](../../tests/test_tool_scope.py)

## 宿主如何扩展工具目录

**公共目录。** 按[加载方式](skills-and-plugins.md#加载方式)选择包内清单、显式函数列表或旧版可信目录。三种方式都保留需要沙箱的内置定义。

**Worker 私有定义。** 调用 `remove = state.register_tools([echo])` 注册私有工具，`remove()` 只撤销本次注册，不能删除后来注册的同名工具。支持函数或 `ToolSpec`，整组检查公开字段、名称和定义 ID 冲突。更新同一来源的工具组时，用 `state.replace_tool_set(old, new)` 原子替换，`old` 传上次注册的 `ToolSpec` 实例，按对象身份匹配，失败时恢复原表。替换时仍应用累计的范围限制和包装。注册和替换由 Worker 管理。内存 Skill 可用 `state.register_skills([guide])` 登记，`guide` 是可附带工具的 `SkillSpec`。[Worker 注册入口](../../src/agent_org/harness/runtime.py) · [定义与撤销](../../src/agent_org/harness/capabilities/tools/registry.py)

**字段与说明。** 本地工具按函数签名、文档字符串和 `Annotated` 约束生成 Schema。[运行时包装器](../../src/agent_org/harness/capabilities/tools/contracts.py)从发布签名移除内部参数，调用时由可信代码补齐，包装受保护工具时要保留注入路径。旧版常驻插件可在 `tool_instructions` 中将函数名映射到说明文件，直接注册时可用 `with_instructions(function, path)`。Skill 的说明写入正文。`tool-example` 块包含 `tool`、`intent`、`arguments`，按可见工具的 Schema 校验后渲染。工具通过 `tool_operation_schemas` 显式声明多操作参数时，模型提交与 `operation` 同级的业务字段，执行前由框架重组。函数名不决定操作分支。[说明与示例渲染](../../src/agent_org/harness/capabilities/tools/documentation.py) · [操作分支](../../src/agent_org/harness/capabilities/tools/operation_contracts.py)

### 声明沙箱工具

普通同步函数可以直接注册，也可以写 `@tool` 或 `@tool()`。工具按关键字传参，允许仅限关键字的参数。含仅限位置参数的函数、生成器函数、异步生成器函数和协程函数会在声明或注册时触发 `TypeError`，错误信息包含入口名称和原因。

[`@tool(backend="sandbox")`](../../src/agent_org/harness/capabilities/tools/decorators.py) 声明函数需要沙箱服务，保留原函数名和业务签名。装饰器不自动注册函数。只有可信来源的工具才应注册到宿主，工具的 Python 函数体在宿主进程内运行，沙箱权限约束通过[操作接口](../../src/agent_org/sandbox/operations.py)发起的请求。

以下示例自定义一个读取工具，在没有挂载沙箱时检查拒绝回执。

```python
from agent_org.harness.capabilities.tools import tool
from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.context.messages import ToolCall
from agent_org.sandbox import operations as sandbox


@tool(backend="sandbox")
def read_document(path: str, offset: int = 0) -> dict[str, object]:
    """读取一页文档，offset 为 UTF-8 字节偏移。"""
    return sandbox.read_file(path, offset=offset)


tools = ToolAdapter([read_document])
call = ToolCall("doc-1", "read_document", {"path": "报价.txt"})
result, = tools.execute_tool_calls([call])
assert result.content["error"]["code"] == "PERMISSION_DENIED"
```

实际执行时，独立调用方按[接入示例](tool-adapter.md#直接接入沙箱)提供绑定和凭证。宿主中可用 `state.register_tools([read_document])` 注册，挂载后新增的工具也能使用本代绑定。业务函数不声明 `invoke`、`auth` 或 `sandbox` 参数。模型只能提交本步定义公开的字段。

当参数约束依赖宿主配置时，可像[内置读取工具](../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py)一样使用 `from __future__ import annotations` 延后解析注解。公共目录、`state.register_tools()` 和独立适配器都在注册时固定本地函数的业务字段。后续快照和校验沿用本次登记的约束，撤销后重新注册才读取新配置。Python 函数默认值在定义时求值，动态限额应放在延后解析的注解里。

沙箱接口只在本次同步调用的执行线程内有效。一个工具调用最多发起一次沙箱操作。扩展重复调用 `forward()` 或函数变换重复执行时，各次执行共用同一入口。即使第一次操作失败或被拒绝，第二次也会在访问沙箱前被阻止。已经发生的操作不会回滚。调用退出后，保留下来的上下文不能再次访问该入口。

工具可以加工接口返回的内容，再返回自己的业务结果。只有[完整送达的原始读取回执](windows-sandbox.md#文件读写)才能建立覆盖依据。

## 宿主批次前置处理器

[宿主工具入口](tool-adapter.md#批次准备与派发)按 `ToolSpec.id` 选择处理器。每个处理器接收自己的 [`BatchInput`](../../src/agent_org/harness/worker_dispatch.py)，其中包括 Worker、回合、步骤、批次标识，筛选后的调用和 Schema 副本，以及 `cancelled()`。处理器返回上下文管理器，进入后提供单次调用的上下文工厂或 `None`。输入不含完整快照或沙箱凭证。

下面的接入片段假设宿主已通过 `state.register_tools([echo])` 注册普通函数，并准备好 `calls`。注册处理器时使用定义 ID `host.echo`。先注册处理器，再生成用于此次调用的快照。

```python
from collections.abc import Iterator
from contextlib import contextmanager

from agent_org.harness.worker_dispatch import BatchInput


@contextmanager
def prepare(batch: BatchInput) -> Iterator[None]:
    """准备资源前检查本批的取消状态。"""
    if batch.cancelled():
        raise InterruptedError()
    yield None


remove = state.add_batch_hook({'host.echo'}, prepare)
try:
    snapshot = host.tools.snapshot(state=state)
    with host.tools.before_tool_batch(calls, state=state, snapshot=snapshot) as dispatch:
        results = dispatch()
finally:
    remove()
```

处理器可在上下文退出时释放整批资源。沙箱通过这个接口在派发前固定[同批写入条件](windows-sandbox.md#文件读写)。注册、准备失败和并发撤权的用例见[宿主与工具测试](../../tests/README.md#宿主与工具)。

## Worker 使用第三方 MCP 服务

宿主为每个 Worker 单独接入服务，选择远端工具原名，获准的代理从后续快照起发布。本机沙箱的命令审批不覆盖 MCP 连接和远端执行。探测、配置和恢复见[MCP 客户端](mcp-client.md#给业务设置页的接口)。
