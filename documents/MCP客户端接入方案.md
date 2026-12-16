# Agent-org Worker 接入第三方 MCP 工具

**状态：第一种方案已实现。** Worker 的会话级 MCP 客户端把宿主勾选的远端工具逐个注册到现有 `ToolAdapter`。模型按工具名和业务字段发起调用。内置工具由本地函数执行，远端调用通过对应的 stdio 或 Streamable HTTP 连接发出。

## 连接范围

Agent-org 仅作为 MCP 客户端。每个 Worker 会话使用一个 `MCPServices` 管理所选服务的连接，获准的工具注册到共享适配器中该 Worker 的私有作用域。每项服务可以单独启停。运行时通过 `attach_mcp` 和 `detach_mcp` 维护连接归属。服务刷新时使用本 Worker 的作用域原子替换工具集合，继续遵守之前收紧的范围。[客户端回归](../tests/test_mcp_client.py)

## 给业务设置页的接口

以下是同步 Python 宿主接口。异步 Web 路由可在线程池中调用它们。每个 Worker 会话持有一个管理器，业务层保存每项服务的配置，重启时逐项恢复。用户提交的 HTTP 地址由宿主按项目的网络访问范围审核；本地启动命令和认证环境变量映射由可信宿主配置。对外提供表单时，只将用户有权选择的端点和凭据绑定到对应项目。

```python
from agent_org.harness.capabilities import CapabilityManager
from agent_org.harness.capabilities.mcp.client import ServiceSelection, test_connection

manager = CapabilityManager()  # 宿主启动一次
state = manager.open_worker('quote-1')
services = manager.open_mcp(state)
draft = {
    "id": "quotes",
    "endpoint": {"transport": "streamable-http", "url": "https://quotes.example/mcp"},
}
config = ServiceSelection.model_validate(draft)
probe = test_connection(config)
if probe.state == "connected":
    # 设置页展示 probe.catalog；用勾选的远端原名提交本服务的完整选择。
    saved = {**draft, "enabled": True, "tools": ["get_quote"]}
    status = services.configure(ServiceSelection.model_validate(saved))
    # 此时将 manager.tools 和所属 state 交给 Worker。可用 statuses() 刷新服务状态与目录。
    rows = [service.model_dump(mode="json") for service in services.statuses()]
    # 去掉某个工具时提交剩余名称；空列表表示服务保持连接，工具全部关闭。
    services.configure(ServiceSelection.model_validate({**saved, "tools": []}))
    # 关闭整项服务会断开连接；下面的配置保留勾选项供下次启用。
    services.configure(ServiceSelection.model_validate({**saved, "enabled": False}))
manager.close_worker(state)
# 宿主整体退出时再调用 manager.close()。
```

| 接口或字段 | 业务语义 |
|---|---|
| `test_connection(config)` | 建立临时连接、握手、逐页列举工具并释放资源。测试不发布工具，也不调用任何业务工具。读取 `state` 和 `error` 可区分成功与出错阶段 |
| `services.configure(config)` | 以 `id` 更新**一项服务**；其他服务保持各自选择。默认 `enabled=false`，`tools=[]`。启用后只发布原名出现在所选集合、当前目录可用且符合会话授权的工具 |
| `services.statuses()` | 返回本会话每项已配置服务的 `id/state/selected/catalog/error`。目录项包含远端原名、公开名、用途、输入 Schema 及 `issue`。有 `issue` 的项应在界面标为不可启用。关闭时可保留最近的目录，重新探测可取得实时目录 |
| 保存与恢复 | 宿主保存 `config.model_dump(mode="json")`，新会话用 `ServiceSelection.model_validate(saved)` 并调用 `configure`。失败后可显式重新应用配置。服务端新增的工具默认未选中 |

HTTP 认证示例为 `"headers_from_env": {"Authorization": "QUOTES_AUTH_HEADER"}`，该变量的值应是完整请求头值。本地进程配置示例为 `{"transport": "stdio", "command": "python", "args": ["-m", "quote_service"]}`，可通过 `env_from_host` 列出需要额外传入的宿主环境变量名。握手、目录发现和业务调用期限在[项目运行配置](../src/agent_org/harness/configuration.py)中调整。

## 路线选择

| 方案 | 对 Worker 的影响 | 判断 |
|---|---|---|
| 每个授权的远端工具成为一个正常工具 | 模型能看到各工具的用途、字段和约束，继续使用现有本地工具 | **推荐。** 主要工作是让工具快照能够保留第三方提供的 Schema |
| 提供一个通用的 `call_mcp(server, tool, arguments)` | 模型需要自己选服务、选工具，再构造嵌套参数 | 适合人工连通性调试。对模型而言会失去逐工具的字段提示，增加一层参数包装 |
| Worker 的所有工具一律经 MCP 调用 | 本地工具也要处理连接、取消和会话恢复 | 适用于明确要求工具统一跨进程执行的部署。目前没有这个前提 |

DSH 的 MCP 客户端采用第一条路线。它读取远端工具的 `inputSchema`，用带服务名的本地名称注册，转发时使用远端原名。Agent-org 已实现这一映射，使用自己的 Python 调度和回合快照。[远端工具映射](../src/agent_org/harness/capabilities/mcp/remote_tools.py)

## 一次报价查询怎么走

假设宿主给报价 Worker 授权了服务 `quotes` 的 `get_quote`。以下名称和数据仅用于说明设计。

1. **宿主连接。** 从可信配置取得服务地址、凭据引用和本会话允许的工具名。客户端建立连接，调用 `initialize()`，核对服务端是否声明工具能力。
2. **客户端发现。** 用 `list_tools()` 读完所有目录分页，取远端目录与宿主授权的交集。为 `get_quote` 生成本地名称 `mcp__quotes__get_quote`，保存它与连接、远端原名和 Schema 的映射。同名冲突应在发布前报告。
3. **Worker 发布。** 下一轮快照同时包含本地 `skill` 和远端报价工具。模型直接提交 `{"quote_id":"Q-17","purpose":"读取供应商报价"}`。工具用途取自远端 description，字段说明取自对应参数，沿用当前项目的提示词约定。
4. **适配器分派。** 用该轮快照验证参数，并在发送前复核授权。框架提取自己的 `purpose`，客户端调用 `call_tool("get_quote", {"quote_id":"Q-17"})`。服务地址、凭据和远端工具名都由注册记录确定。
5. **结果回到原调用。** 保留 `isError`、`structuredContent` 和支持的内容块，将结果关联到 Worker 原来的工具调用 ID。若业务结果带下一页游标，Worker 按原工具的 Schema 续读。此游标与发现工具时的目录分页游标各自独立。[MCP 工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)

## 实现位置

| 位置 | 当前职责 |
|---|---|
| [mcp/client.py](../src/agent_org/harness/capabilities/mcp/client.py) | 管理连接、握手、分页发现、勾选、远端调用和关闭。SDK 提供 `stdio_client`、`streamable_http_client` 和 `ClientSession` |
| [tools/contracts.py](../src/agent_org/harness/capabilities/tools/contracts.py) 和 [tools/schema.py](../src/agent_org/harness/capabilities/tools/schema.py) | 让工具定义能携带显式 Schema 和同步分派入口。本地函数继续从签名生成 Schema；远端工具保留原始对象、数组、枚举、必填项及字段描述。从通用 `**kwargs` 签名反推会丢失这些信息 |
| [tools/extensions.py](../src/agent_org/harness/capabilities/tools/extensions.py) 和 [tools/adapter.py](../src/agent_org/harness/capabilities/tools/adapter.py) | 复用输入扩展、快照和调用准入。插件启停由[插件配置模块](../src/agent_org/harness/capabilities/plugins/manager.py)处理。区分远端原始 Schema 与追加了会话字段的发布 Schema。如果上游已有业务字段 `purpose`，首版报告冲突并跳过该工具，避免覆盖或误删业务值 |
| [agent_loop/loop.py](../src/agent_org/harness/agent_loop/loop.py) 和 [model/protocol_model.py](../src/agent_org/harness/model/protocol_model.py) | 初始化和每轮刷新都从当前工具定义生成模型请求和校验视图。远端工具复用原有的严格参数编解码能力；严格传输面向声明好的顶层字段，依赖任意顶层附加键的服务应使用普通模式 |
| [mcp/remote_tools.py](../src/agent_org/harness/capabilities/mcp/remote_tools.py) 和 [configuration.py](../src/agent_org/harness/configuration.py) | 目录项保存远端名称、字段约束及不支持原因。会话管理器持有连接，所属 Worker 退出时回收。探测与调用期限集中在项目配置；服务地址、命令和凭据引用由宿主提供 |

**连接生命周期。** 每个管理器持有一个后台事件循环，每条连接由同一个异步任务进入和退出 SDK 上下文。同步工具入口把请求提交给该循环。关闭服务时取消本地在途调用并回收连接；远端操作可能已经执行，其结果需单独核实。

**会话与授权。** 会话启动或宿主批准挂载时才连接。stdio 从宿主配置启动本地进程；云端服务使用 Streamable HTTP 和宿主提供的认证信息。模型参数不提供任意地址、命令或认证头入口。宿主为当前 Worker 单独选择获准连接的服务和工具。[MCP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

## 首版范围与故障处理

首版支持两种传输，返回文本块、结构化结果和工具错误。图片等其他内容块返回 `MCP_CONTENT_UNSUPPORTED`。本地支持的输入约束包括明确的对象字段、嵌套对象、数组、枚举及非递归的本地类型引用。不兼容的约束、重复的公开名和保留字段冲突在目录中标注原因。

| 情况 | 预期行为 |
|---|---|
| 服务不可达或初始化失败 | 只标记该服务不可用，本地工具和其他服务继续工作。诊断记录包含服务标识和失败阶段 |
| 工具目录变化或授权撤销 | 收到目录变化通知后，刷新期间暂时撤下该服务的工具。读完所有页后一次发布符合当前选择的新目录；旧快照调用在本地被拒绝 |
| 参数不合规、业务失败 | 入参错误在本地给出字段路径。远端 `isError=true` 的结果按工具错误交给原调用方，分别统计参数拒绝、权限拒绝和传输故障 |
| 请求发送后断线、超时或取消 | 向模型返回 `outcome: "unknown"`、已知的传输原因和核实建议，保留原调用号。重连可以重做握手和发现；原业务动作不自动重放，特别是发送、写入等有副作用的操作 |
| Worker 重启 | 从宿主已保存的服务选择和当前授权重建连接与快照。已有工具结果沿用原记录，缺少配对回执时报告结果未知。连接恢复后可按业务编号或远端回执调用已授权的只读查询接口，无法确认时向用户报告待核实 |

## 实施与验收

1. **先验契约。** 在隔离服务中定义带必填字段、枚举和分页游标的报价工具。对比原始 Schema、普通与严格模式实际发送的工具定义，以及远端实际收到的参数。无权限、同名和 `purpose` 冲突各自有可检查的结果。
2. **打通正常调用。** 用同一个 Worker 先执行本地 `skill`，再读两页远端报价。断言每次调用 ID 都能关联结果，远端没有收到本地的 `purpose`，第二页使用第一页返回的业务游标。
3. **验证故障隔离。** 用测试服务模拟目录刷新、撤权、慢响应、断线和重启。报价 Worker 等待远端时，纪要 Worker 仍能使用本地工具。断线后检查测试服务的写入计数，确认未重复执行。
4. **再验证模型使用效果。** 用固定任务和权限配置，对照首次参数合法率、纠错次数、重复调用、任务完成率、耗时及上下文开销。协议和 Schema 测试通过只能证明接入正确；比较真实模型效果须另按用户授权执行。

现有隔离回归覆盖上述协议接入、目录刷新、授权隔离、超时后的未知结果，以及 stdio 和 Streamable HTTP 两种传输。报价服务和模型响应均来自测试夹具。第四项的真实模型效果对照仍需单独验证。[客户端回归](../tests/test_mcp_client.py) · [报价服务夹具](../tests/fixtures/mcp_quotes.py)
