# 现有架构｜Worker 接入第三方 MCP 工具

Agent-org 作为 MCP 客户端，通过 stdio 或 Streamable HTTP 连接第三方服务。
宿主为每个 Worker 单独选择服务和工具。模型看到逐个发布的函数工具，例如
`mcp__quotes__read`，与本地工具共用同一步骤的工具快照和分派入口。
端点、进程命令、认证配置及远端工具原名由宿主和客户端管理。

## 初始化和连接归属

1. [Host](../src/agent_org/host/application.py) 创建共享能力目录和适配器。
   `state = host.open_worker("报价")` 建立独立的 `WorkerRuntime`，此时尚未连接 MCP。
2. [能力管理器](../src/agent_org/harness/capabilities/manager.py) 的
   `services = host.capabilities.open_mcp(state)` 创建一个
   [MCPServices](../src/agent_org/harness/capabilities/mcp/client.py)。
   `host.tools.worker_state(state)` 核对归属，跨宿主传入状态会抛出
   `WORKER_SCOPE_MISMATCH`。[WorkerRuntime](../src/agent_org/harness/runtime.py)
   通过 `attach_mcp` 限制同时只能挂载一个管理器，重复挂载会抛出
   `MCP_SERVICE_SCOPE_UNAVAILABLE`。
3. 管理器通过 AnyIO 的 `BlockingPortal` 运行后台事件循环，向 Worker 登记中断与清理回调。
   每个启用的服务由一个 `_Binding` 管理连接、工具目录和在途请求。
   同一异步任务进入和退出传输及 SDK 会话，宿主通过同步 Python 接口管理服务。
4. `state.interrupt_calls()` 通知管理器取消在途请求，保留连接供后续调用。
   `host.close_worker(state)` 先停止新调用并等待回合和批次结束，再清理管理器。
   也可用 `services.close()` 单独停止该 Worker 的全部 MCP 服务，释放后台资源并
   `detach_mcp`。其他 Worker 的同名服务使用各自的连接。

## 给业务设置页的接口

当前仓库提供配置模型和同步 Python 接口。接入方负责界面、端点准入、可信命令、
凭据绑定及配置持久化。stdio 由宿主经 SDK 启动进程，HTTP 由客户端直接连接。
[本地沙箱的批次处理](../src/agent_org/harness/sandbox_tools.py)不为 MCP 代理提供
命令审批或网络访问控制。

### 配置与状态

[ServiceSelection](../src/agent_org/harness/capabilities/mcp/client.py)
描述单项服务。配置及端点均拒绝未声明的字段，输入字典用
`ServiceSelection.model_validate(data)` 校验。校验错误在建连前抛出。

| 字段 | 约束及含义 |
|---|---|
| `id` | 匹配 `^[a-z][a-z0-9_-]*$`，在该管理器中标识一项服务 |
| `endpoint` | 字典按 `transport` 区分 `stdio` 和 `streamable-http` |
| `enabled` | 严格布尔值，默认 `false` |
| `tools` | 完整的远端工具原名集合，默认空集。名称去重，未在当前目录出现的名字也能保留在选择中 |

`StdioEndpoint` 需要非空 `command`，`args` 是参数序列，`env_from_host` 列出从宿主
环境额外传入的变量名。`HttpEndpoint` 需要 HTTP 或 HTTPS 地址。例如以下配置在建连时
读取 `QUOTES_AUTH_HEADER` 的完整值作为请求头。

```json
{
  "id": "quotes",
  "endpoint": {
    "transport": "streamable-http",
    "url": "https://quotes.example/mcp",
    "headers_from_env": {"Authorization": "QUOTES_AUTH_HEADER"}
  },
  "enabled": true,
  "tools": ["read"]
}
```

| 接口 | 对连接和工具目录的影响 |
|---|---|
| `test_connection(config)` | 即使配置未启用也建立临时连接，握手、列完目录后关闭。返回探测状态，不登记服务、不发布或执行业务工具 |
| `services.configure(config)` | 串行应用一个 ID 的完整配置并返回实际状态。新启用、变更端点或失败后重新启用时建立新连接。同端点保持连接时只应用选择，沿用当前目录 |
| `services.statuses()` | 返回各项服务状态的深拷贝，无网络探测或强制刷新。每项包含 `id`、`state`、`selected`、`catalog` 和 `error` |
| `config.model_dump(mode="json")` | 生成接入方可以保存的配置。重建 Worker 后按当前授权校验配置并逐项调用 `configure` |

状态 `state` 有 `disabled`、`connected` 和 `failed` 三种。`selected` 是配置的原名集合，
`catalog` 是已读取的工具目录。`enabled=true` 且 `tools=[]` 可保持连接并撤下全部工具。
`enabled=false` 会关闭服务，同端点可保留上次目录。停用时需要保留勾选项就要一并提交
`tools`。判断模型能否使用某项工具，应检查该步骤快照，单看连接状态或选择均不够。

### 用隔离报价服务接入 Worker

从项目根目录运行，先按 [Harness 依赖](../src/agent_org/harness/requirements.txt)
准备 Python 环境并将 `src` 加入 `PYTHONPATH`。示例只启动
[本地报价夹具](../tests/fixtures/mcp_quotes.py)，直接通过共享适配器调用，无需模型或真实服务。

```python
from pathlib import Path
import sys

from agent_org.harness.capabilities.mcp.client import (
    ServiceSelection,
    StdioEndpoint,
    test_connection,
)
from agent_org.harness.capabilities.tools.presentation import PurposeExtension
from agent_org.harness.context.messages import ToolCall
from agent_org.host import Host

fixture = Path("tests/fixtures/mcp_quotes.py").resolve()
draft = ServiceSelection(
    id="quotes",
    endpoint=StdioEndpoint(command=sys.executable, args=("-s", str(fixture))),
)
probe = test_connection(draft)
assert probe.state == "connected", probe.error
assert any(item.name == "read" and item.issue is None for item in probe.catalog)

with Host(sandbox_directory=None) as host:
    state = host.open_worker("报价")
    # 直接调用时显式安装与 AgentLoop 相同的用途扩展。
    state.extensions.add(PurposeExtension())
    services = host.capabilities.open_mcp(state)
    saved = {**draft.model_dump(mode="json"), "enabled": True, "tools": ["read"]}
    status = services.configure(ServiceSelection.model_validate(saved))
    assert status.state == "connected", status.error

    snapshot = host.tools.snapshot(state=state)
    call = ToolCall(
        "报价第一页",
        "mcp__quotes__read",
        {"currency": "CNY", "purpose": "核对人民币报价"},
    )
    result, = host.tools.execute_tool_calls([call], state=state, snapshot=snapshot)
    assert result.tool_call_id == call.id
    assert result.content["structuredContent"] == {
        "args": {"currency": "CNY"},
        "calls": 1,
        "next": 1,
    }
    host.close_worker(state)
```

夹具把业务游标放在 `structuredContent.next`。第二次调用使用新调用号，参数为
`{"currency":"CNY","cursor":1,"purpose":"续读人民币报价"}`，返回的 `next` 为
`null`。业务分页由具体工具定义，与客户端发现目录使用的 `nextCursor` 相互独立。

## 从目录发现到发布

[客户端](../src/agent_org/harness/capabilities/mcp/client.py)调用
`ClientSession.initialize()`，确认服务声明了工具能力。随后用 `list_tools()` 逐页读取，
直到 `nextCursor` 为 `None`。服务未声明工具能力时报告 `MCP_TOOLS_UNAVAILABLE`，
目录游标重复时报告 `MCP_REPEATED_CURSOR`。握手、初次发现和后续列目录使用
[配置文件](../src/agent_org/harness/configuration.py)中的 `MCP_DISCOVERY_TIMEOUT_SECONDS`。
单次业务调用、SDK 读取和 HTTP 客户端使用 `MCP_CALL_TIMEOUT_SECONDS`。

[远端工具映射](../src/agent_org/harness/capabilities/mcp/remote_tools.py)为每项工具生成
`RemoteTool`，保存 `name`、`public_name`、`description`、`input_schema` 和 `issue`。
有 `issue` 的项保留在目录，发布时跳过。

- 公开名为 `mcp__<服务 ID>__<处理后的原名>`。原名中不属于 `A-Z`、`a-z`、数字、
  下划线或连字符的字符逐个替换为下划线。公开名超过 64 个字符或同一服务全部分页中
  出现重名时标记问题，重名的各项都跳过。
- 输入 Schema 先经 Draft 7 检查。顶层必须明确为 `object` 且不含顶层 `anyOf`。
  支持嵌套字段、数组、枚举、必填项、额外属性规则、数值和长度等约束。
  客户端展开 `#/$defs/名称` 和 `#/definitions/名称` 形式的本地非递归类型引用。
  不支持的关键字、外部引用、循环或缺失的引用会产生 `issue`。
- 顶层 `properties` 或 `required` 中的 `purpose` 与用途扩展冲突。
  顶层 `properties` 也不能声明 `auth`、`worker_id`、`conversation_id`、`run_id`、
  `batch_id` 或 `snapshot`。调用时这些宿主保留字段同样会被拒绝。

`_Binding.apply` 选出已勾选且无问题的目录项，生成带显式 Schema 的同步代理
`ToolSpec`，并通过 `state.replace_tool_set(old, new)` 原子更新本 Worker 的私有定义。
[ToolScope](../src/agent_org/harness/capabilities/tools/scope.py)沿用
`state.restrict_tools(...)` 按公开名收紧的范围和包装规则。重新配置服务不能恢复被排除的工具。
[注册表](../src/agent_org/harness/capabilities/tools/registry.py)还会检查与其他来源的
名称及工具 ID 冲突，替换失败时回滚该次注册表改动。

## 目录刷新和调用准入

- **服务端通知。** 收到 `ToolListChangedNotification` 后，连接任务撤下本服务旧工具，
  重新读完所有页再发布。读目录期间再次收到通知就丢弃这次结果并重读。
  刷新期间连接可以仍显示 `connected`，目录暂时为空。新出现的工具只有原名已经在选择中
  且符合授权才会发布。
- **宿主改选。** 同一连接只改勾选时，保留项可复用原代理。重复提交相同选择不会重新建连。
  撤下或变更非空旧集合会更新 Worker 的工具版本，旧快照中尚未准入的调用可能整体失效。
  重新取快照后，其他服务和本地工具仍按各自授权使用。取消勾选不会追溯撤销已发出的远端操作。
- **模型请求。** [AgentLoop](../src/agent_org/harness/agent_loop/loop.py) 初始化时补装
  `PurposeExtension` 并冻结扩展，每个模型步骤重新获取
  [工具快照](../src/agent_org/harness/capabilities/tools/snapshot.py)。
  模型调用 MCP 工具须提供含非空白字符的字符串 `purpose`。直接使用宿主适配器时，是否要求该字段
  取决于快照实际安装的扩展。
- **执行。** [适配器](../src/agent_org/harness/capabilities/tools/adapter.py)按本步
  [Schema](../src/agent_org/harness/capabilities/tools/schema.py)校验参数，
  [分派器](../src/agent_org/harness/capabilities/tools/dispatcher.py)复核步骤、绑定及当前函数。
  [输入扩展](../src/agent_org/harness/capabilities/tools/extensions.py)取走 `purpose`。
  客户端在发送前再检查 Worker、会话、目录变化标志、原名选择和目录项身份。
  示例中的实际调用为 `session.call_tool("read", {"currency": "CNY"})`。

## 故障处理与恢复

正常回执按原调用 ID 返回 `ToolMessage`。内容包含 `success`、`isError`、文本块
`content` 和 `structuredContent`。`isError=true` 表示已收到远端工具失败回执，
此时 `success=false`。任一内容块为非文本类型时，整份响应改为
`MCP_CONTENT_UNSUPPORTED` 错误。

| 情况 | 调用方观察到的结果 |
|---|---|
| 无法连接或发现目录失败 | 服务为 `failed`，`error` 提供 `connect`、`list_tools` 等阶段及原因。首次启用等待超时可报告 `discover: TimeoutError`。失败服务撤下自身工具 |
| 工具未发布或参数错误 | [参数校验](../src/agent_org/harness/capabilities/tools/validation.py)返回 `UNKNOWN_TOOL`、`INVALID_TOOL_ARGUMENTS`、`INVALID_TOOL_PURPOSE` 等错误，`issues` 包含字段路径和规则 |
| 通过参数校验后失去准入资格 | 分派器可返回 `TOOL_REVOKED`。若在 MCP 发送前的最后检查失败，返回 `MCP_TOOL_UNAVAILABLE` 和 `status="not_started"` |
| 在途请求被取消 | 返回 `MCP_CALL_CANCELLED`，只能确认本地已取消等待 |
| SDK 抛出 `McpError` | 返回 `MCP_REQUEST_ERROR` 并保留 `error.rpc_code`。连接关闭会停止该服务，其他 RPC 错误包括请求超时不会由此分支主动断开 |
| 客户端等待超时或其他调用异常 | 返回 `MCP_CALL_UNCONFIRMED`，`reason` 记录异常类型，停止该服务并保留 `call_tool` 阶段诊断 |

后三种情况都通过[未知结果处理](../src/agent_org/harness/capabilities/mcp/__init__.py)
返回 `outcome="unknown"`。客户端不会自动重放业务调用。连接失败后，接入方可重新
`configure`。涉及发送或写入时，使用当前获准的只读工具按业务编号或回执号核实。
无法确认时向用户报告结果待核实。

[ConversationSession.restore](../src/agent_org/harness/session.py)沿用历史中已有的回执。
对缺少配对结果且工具名以 `mcp__` 开头的调用，按原 ID 补入 `MCP_CALL_UNCONFIRMED`
和未知结果。会话检查点不保存 MCP 连接或服务选择。重建 Worker 时需由接入方重新挂载
管理器并应用获准的配置。

## 隔离验证范围

- [客户端回归](../tests/test_mcp_client.py)使用 stdio 报价夹具和回环 HTTP 服务，
  覆盖探测、目录分页、选择与停用、配置序列化后重新应用、用途冲突、枚举拒绝、
  业务续读、目录通知、旧快照拒绝、多个服务和 Worker 的隔离、权限收紧及连接失败。
  [能力管理器测试](../tests/test_capability_manager.py)另核对跨宿主挂载拒绝。
- 慢请求用例主动中断等待。断线用例检查临时回执的写入次数，显式重连并恢复会话后，
  按业务编号查询原操作。测试没有直接触发调用期限耗尽，也没有模拟宿主进程自动恢复服务配置。
- 模型回放用模拟 HTTP 响应核对 [ProtocolModel](../src/agent_org/harness/model/protocol_model.py)
  发出的工具字段、调用 ID 和下一次请求中的回执。
  [严格参数编解码](../src/agent_org/harness/capabilities/tools/strict_codec.py)
  在 MCP 用例中只做独立往返断言。现有用例未验证严格模式端到端传输或真实模型效果。
