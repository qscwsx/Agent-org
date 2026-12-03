# Agent-org Worker 接入第三方 MCP 工具

**状态：设计提案，尚未实现。** 建议给 Worker 增加会话级 MCP 客户端，把宿主授权的远端工具逐个注册到现有 `ToolAdapter`。模型继续按工具名和具体参数发起调用。内置工具由本地函数执行，只有远端工具经过 MCP 连接。

## 先区分两个方向

| 谁发起调用 | 需要的能力 | 项目现状 |
|---|---|---|
| 本地 DSH 调用 Agent-org | Agent-org 作为 MCP Server，对外发布工具 | 已有 stdio 服务。通过云端 URL 接单还需要 HTTP 入口和面向事项的宿主接口 |
| Agent-org Worker 调用第三方工具 | Agent-org 作为 MCP Client，发现并调用对方发布的工具 | 当前测试用 SDK 客户端验证本项目服务端，Worker 运行时尚无出站客户端 |

本方案解决第二行。现有服务端的具体用法见[工具 README](README.md)，现有测试的连接方式见 [test_mcp_tools.py](../tests/test_mcp_tools.py)。

## 路线选择

| 方案 | 对 Worker 的影响 | 判断 |
|---|---|---|
| 每个授权的远端工具成为一个正常工具 | 模型能看到各工具的用途、字段和约束，继续使用现有本地工具 | **推荐。** 主要工作是让工具快照能够保留第三方提供的 Schema |
| 提供一个通用的 `call_mcp(server, tool, arguments)` | 模型需要自己选服务、选工具，再构造嵌套参数 | 适合人工连通性调试。对模型而言会失去逐工具的字段提示，增加一层参数包装 |
| Worker 的所有工具一律经 MCP 调用 | 本地工具也要处理连接、取消和会话恢复 | 适用于明确要求工具统一跨进程执行的部署。目前没有这个前提 |

DSH 的 MCP 客户端采用第一条路线。它读取远端工具的 `inputSchema`，用带服务名的本地名称注册，转发时使用远端原名。Agent-org 可以沿用这个边界，保留自己的 Python 调度和回合快照。[DSH 本地参考源码](../../Penetration_agent/deepseek_harness/packages/mcp/mcp-client/src/tools.ts)

## 一次报价查询怎么走

假设宿主给报价 Worker 授权了服务 `quotes` 的 `get_quote`。以下名称和数据仅用于说明设计。

1. **宿主连接。** 从可信配置取得服务地址、凭据引用和本会话允许的工具名。客户端建立连接，调用 `initialize()`，核对服务端是否声明工具能力。
2. **客户端发现。** 用 `list_tools()` 读完所有目录分页，取远端目录与宿主授权的交集。为 `get_quote` 生成本地名称 `mcp__quotes__get_quote`，保存它与连接、远端原名和 Schema 的映射。同名冲突应在发布前报告。
3. **Worker 发布。** 下一轮快照同时包含本地 `skill` 和远端报价工具。模型直接提交 `{"quote_id":"Q-17","purpose":"读取供应商报价"}`。工具用途取自远端 description，字段说明取自对应参数，沿用当前项目的提示词约定。
4. **适配器分派。** 用该轮快照验证参数，并在发送前复核授权。框架提取自己的 `purpose`，客户端调用 `call_tool("get_quote", {"quote_id":"Q-17"})`。服务地址、凭据和远端工具名都由注册记录确定。
5. **结果回到原调用。** 保留 `isError`、`structuredContent` 和支持的内容块，将结果关联到 Worker 原来的工具调用 ID。若业务结果带下一页游标，Worker 按原工具的 Schema 续读。此游标与发现工具时的目录分页游标各自独立。[MCP 工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)

## 要改哪些代码

| 位置 | 建议改动 |
|---|---|
| `src/agent_org/harness/mcp/client.py`（拟新增） | 管理 SDK 连接、握手、分页发现、远端调用和关闭。本机项目环境已核对 MCP Python SDK 1.30.0，提供 `stdio_client`、`streamable_http_client` 和 `ClientSession` |
| [tools/contracts.py](../src/agent_org/harness/tools/contracts.py) 和 [tools/schema.py](../src/agent_org/harness/tools/schema.py) | 让工具定义能携带显式 Schema 和同步分派入口。本地函数继续从签名生成 Schema；远端工具保留原始对象、数组、枚举、必填项及字段描述。从通用 `**kwargs` 签名反推会丢失这些信息 |
| [tools/extensions.py](../src/agent_org/harness/tools/extensions.py) 和 [tools/adapter.py](../src/agent_org/harness/tools/adapter.py) | 复用输入扩展、插件启停、快照和调用准入。区分远端原始 Schema 与追加了会话字段的发布 Schema。如果上游已有业务字段 `purpose`，首版报告冲突并跳过该工具，避免覆盖或误删业务值 |
| [agent_loop/loop.py](../src/agent_org/harness/agent_loop/loop.py) 和 [model/protocol_model.py](../src/agent_org/harness/model/protocol_model.py) | 初始化绑定与每轮刷新都从当前工具定义生成模型请求和校验视图。模型适配器已支持字典形式的工具定义。严格模式先解码模型参数，再按业务约束验证并发送；遇到无法等价表达的 Schema 时，给出具体字段和原因 |
| [tools/plugins.py](../src/agent_org/harness/tools/plugins.py) 和 [configuration.py](../src/agent_org/harness/configuration.py) | 由会话插件持有连接，沿用宿主的取消、资源清理和插件授权入口。超时、并发上限及连接重试参数集中到项目配置；服务地址、启动命令和凭据引用属于宿主的服务配置 |

**同步与异步的接缝。** 当前工具入口要求同步函数，而 MCP SDK 的连接跨多次异步调用存活。建议由会话持有一个后台事件循环，每条连接由同一个异步任务进入和退出 SDK 上下文。同步工具入口把请求提交给该循环，已有 Worker 执行线程等待对应结果。关停先停止接单、通知在途调用取消，再由连接所有者释放流、会话和子进程。每次调用单独创建事件循环会破坏连接复用和清理顺序。

**会话与授权。** 会话启动或宿主批准挂载时才连接。stdio 从宿主配置启动本地进程；云端服务使用 Streamable HTTP 和宿主提供的认证信息。模型参数不提供任意地址、命令或认证头入口。Worker 导入第三方工具的授权与入站 MCP Server 对外发布工具的授权分别配置，避免一次挂载把能力意外转授给另一个客户端。[MCP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

## 首版范围与故障处理

建议先用一个隔离的 stdio 报价服务打通完整路径，再用同一套用例验证 Streamable HTTP。如果第一个真实接入方只有云端 URL，可对调两个传输的交付顺序。第一阶段交付文本、结构化结果和可识别的错误；图片等其他内容块应显式报告当前支持情况，后续再接入现有模型图片通道。

| 情况 | 预期行为 |
|---|---|
| 服务不可达或初始化失败 | 只标记该服务不可用，本地工具和其他服务继续工作。诊断记录包含服务标识和失败阶段 |
| 工具目录变化或授权撤销 | 收到列表变化通知后重新分页发现，完整校验后一次替换该服务的目录。新增工具从下一轮可见，已撤销或换版的工具在实际发送前拒绝旧快照调用 |
| 参数不合规、业务失败 | 入参错误在本地给出字段路径。远端 `isError=true` 的结果按工具错误交给原调用方，分别统计参数拒绝、权限拒绝和传输故障 |
| 请求发送后断线、超时或取消 | 标记结果未知，保留调用关联。重连可以重做握手和发现；原业务动作不自动重放，特别是发送、写入等有副作用的操作 |
| Worker 重启 | 从宿主已保存的服务选择和当前授权重建连接与快照。需要确认上一次写操作是否成功时，按远端提供的回执或查询接口核实 |

## 实施与验收

1. **先验契约。** 在隔离服务中定义带必填字段、枚举和分页游标的报价工具。对比原始 Schema、普通与严格模式实际发送的工具定义，以及远端实际收到的参数。无权限、同名和 `purpose` 冲突各自有可检查的结果。
2. **打通正常调用。** 用同一个 Worker 先执行本地 `skill`，再读两页远端报价。断言每次调用 ID 都能关联结果，远端没有收到本地的 `purpose`，第二页使用第一页返回的业务游标。
3. **验证故障隔离。** 用测试服务模拟目录刷新、撤权、慢响应、断线和重启。报价 Worker 等待远端时，纪要 Worker 仍能使用本地工具。断线后检查测试服务的写入计数，确认未重复执行。
4. **再验证模型使用效果。** 用固定任务和权限配置，对照首次参数合法率、纠错次数、重复调用、任务完成率、耗时及上下文开销。协议和 Schema 测试通过只能证明接入正确；比较真实模型效果须另按用户授权执行。

首版完成的判据是：一个获授权的 Worker 能发现第三方工具、成功调用并续读，另一会话看不到未授权工具；远端故障后，本地工具仍可用，已发送的操作不会被自动执行第二次。
