# 现有架构｜Worker 运行与恢复

[Host](现有架构_宿主启动与生命周期.md) 通过[能力管理器](../src/agent_org/harness/capabilities/manager.py)
为同一宿主内的 Worker 提供公共工具目录和共享适配器 `host.tools`。
调用方指定 Worker ID、系统指令、会话记录路径和模型，显式创建或恢复
[ConversationSession](../src/agent_org/harness/session.py)。只有调用 `run` 才会进入
[AgentLoop](../src/agent_org/harness/agent_loop/loop.py)，由它在本回合中交替请求模型和执行工具。
恢复一份记录不会自动继续任务。

## 运行时、工具作用域与历史

`state = host.open_worker(worker_id)` 创建并登记一个
[WorkerRuntime](../src/agent_org/harness/runtime.py)。同一宿主内不能同时打开两个同名 Worker。
`WorkerToolState` 是 `WorkerRuntime` 的兼容别名。插件开关、Skill 激活状态、MCP 连接和沙箱绑定
由各 Worker 分别持有。[ToolScope](../src/agent_org/harness/capabilities/tools/scope.py)
维护工具注册表、扩展、批次钩子、可见范围和当前步骤。调用方通过 `state.register_tools(...)`
注册私有工具并取得撤销函数，通过 `state.replace_tool_set(old, new)` 替换工具集。
直接调用共享适配器时，`state=state` 和 `scope=state.scope` 二选一。
参见[宿主直接调用](现有架构_工具适配器与调用流程.md#宿主直接调用)。

**历史归属。** 带 Worker 的 `restore` 或首次 `run` 会向
[宿主的历史路径索引](../src/agent_org/harness/context/history.py)登记解析后的 JSONL 路径。
同一 Worker 只能重复登记原路径，其他 Worker 不能认领此路径。
[Host](../src/agent_org/host/application.py) 完成该 Worker 的回收后释放登记。
索引只属于这个 Host 实例，不提供跨宿主或跨进程文件锁。

**执行互斥。** 同一个会话实例的 `run`、`run_maintenance` 和 `close_context` 共用执行锁。
`run` 还要取得该 Worker 的回合执行权，两个会话实例不能同时在同一 Worker 上运行回合。
取得执行权后，会话核对 JSONL 字节数和检查点文件标识、修改时间。若提示会话已有更新，
应丢弃旧实例，重新调用 `restore`。这些检查不校验文件内容是否被等长改写。

**记录与通知。** 新会话在写入首条用户消息前先保存含 Worker 身份的 `running` 检查点。
同批工具返回后，循环先逐条追加整批回执，再发出 `tool_end`。回调收到输出的深拷贝，
调用时已释放保护活动状态的锁，回合执行锁仍由 `run` 持有。即使回调抛出异常，
原调用号与已写入的结果也能从记录恢复。[归属、过期实例与回调测试](../tests/test_tool_scope.py)

## 开始和继续一段对话

下例使用调用方准备的模型适配器 `model` 和全新的 JSONL 路径 `journal`，不启用本机沙箱。
运行前安装[运行依赖](../src/agent_org/harness/requirements.txt)，并将项目的 `src` 加入 `PYTHONPATH`。

```python
from threading import Event

from agent_org.harness.session import ConversationSession
from agent_org.host import Host

prompt = "核对报价并说明差异。"
with Host(sandbox_directory=None) as host:
    state = host.open_worker("quote-1")
    conversation = ConversationSession(prompt, journal)
    reply = conversation.run(
        "先列出待核对的字段。",
        model=model,
        adapter=host.tools,
        state=state,
        cancel_event=Event(),
    )

# 重启后，用原 ID 和原路径恢复。传入新宿主的适配器和状态后，续聊可省略 state。
with Host(sandbox_directory=None) as host:
    state = host.open_worker("quote-1")
    restored = ConversationSession.restore(prompt, journal, adapter=host.tools, state=state)
    follow_up = restored.run(
        "按重要性排序。",
        model=model,
        adapter=host.tools,
        cancel_event=Event(),
    )
```

同一会话续聊可以继续调用原实例的 `run`。每个回合都要传入模型、适配器和取消事件。
首次运行尚未关联 Worker 的会话时必须显式传入 `state`。
`run(..., on_event=callback)` 可观察流状态、文本、用量和工具起止。
`conversation.request_cancel()` 请求中断当前回合或维护操作。
`state.request_cancel()` 还会关闭该 Worker 的工具作用域，阻止后续派发。

### 读取检查点与绑定 Worker

1. **重建运行状态。** 调用方重新装配私有工具、Skill、插件选择和 MCP 连接。
   沙箱重启后先核实原绑定，再用 `state.attach_sandbox(manager, auth=saved_id)` 挂载，
   然后带该 Worker 恢复会话。`host.open_worker(..., binding=...)` 用于新建绑定。
   宿主退出会保留可恢复的沙箱授权引用，显式 `host.close_worker(state)` 会结束本宿主管理的绑定。
   [沙箱绑定恢复](现有架构_Windows沙箱接入与验收.md#暂停重绑与恢复)
2. **重建历史。** 回合收尾时，会话用临时文件替换 `journal.with_suffix(".checkpoint.json")`。
   检查点保存版本、状态、消息、JSONL 字节偏移、激活的 Skill ID、最近用量和已知归属。
   [恢复逻辑](../src/agent_org/harness/context/recovery.py)读取检查点消息，再追加偏移后的 JSONL 记录。
   无检查点时读完整日志。旧格式缺少整数偏移时，只有日志记录数更多才改用整份日志。
   无法解析的 JSON 或越界、未对齐换行的整数偏移会使恢复失败，原文件保留。
3. **核对身份。** 同时传入 `adapter` 和 `state` 时，`restore` 立即核对 Worker ID。
   检查点记有 `sandbox_agent` 时还须挂载同一 Agent 的沙箱，若另存了 `sandbox_task`，
   则项目 ID 和事项 ID 也须一致。旧记录缺少身份字段时，只能核对已保存的字段。
   调用方须另行确认路径归属，首次续聊时补记身份。省略这两个参数可以先读历史，
   身份检查、路径登记及缺失沙箱回执的核实留到关联 Worker 时进行。

### 补齐缺失的工具回执

已保存的回执按原调用号保留。对助手消息中没有配对结果的调用，会话在内存中补齐工具消息，
不会自动重发原请求。不同来源的处理如下。

| 调用来源 | 缺失回执时的处理 |
| --- | --- |
| 已挂载的沙箱操作 | [SandboxTools.recovered](../src/agent_org/harness/sandbox_tools.py) 核对投递记录和原调用回执。除原结果外，还可能返回未派发、结果正文未保留或旧绑定状态未知。 |
| `mcp__` 开头的远端工具 | 补记 `MCP_CALL_UNCONFIRMED` 和 `outcome="unknown"`。可用已授权的只读查询工具按业务编号或回执号核实。[MCP 故障处理](现有架构_MCP客户端接入.md#故障处理与恢复) |
| 其他工具 | 补记 `TASK_CANCELLED`。这条记录不能证明外部操作从未发生。没有沙箱身份的旧记录若关联了未挂载沙箱的 Worker，缺失的沙箱操作回执也按取消处理。 |

绑定沙箱后，`conversation.interject(text)` 将用户补充排队并解除前台等待。
`pause()` 请求暂停，已启动的后台作业可保留。`resume()` 恢复已确认的暂停绑定，
已中断的回合仍需调用方再次执行 `run`。重启或重绑后，旧作业短编号不能用于操作新作业。
[暂停与恢复测试](../tests/test_sandbox_harness.py) · [MCP 断连与核实测试](../tests/test_mcp_client.py)

### 恢复已读 Skill

模型从系统消息中的目录取准确名称，任务点名或明显匹配时先调用 `skill`。
参数只有一个必填字符串，例如 `{"name":"office/excel-analysis"}`。大小写和首尾空格参与匹配。
新调用不接受 `query` 或 `purpose`，也没有列目录指令。
文件型 Skill 返回绝对路径、基础目录、相对资源说明和正文，内存型只返回正文。
正文保存在原工具消息中，读取 Skill 不会增加沙箱权限。
[Skill 读取](现有架构_工具使用说明.md#skill) · [Skill 管理器](../src/agent_org/harness/capabilities/skills/manager.py)

`restore` 先取检查点中的 `active_skills`，再按调用号从检查点后的字符串回执补充已读 ID。
没有该字段时扫描全部历史。旧调用可从 `query` 去掉首尾空格后识别，旧版仅作沙箱文档说明的回执除外。
下一次 `run` 才会对照 `state.get_skill_descriptions()`，重新激活当前目录仍允许且尚未激活的项。
撤权不会抹去原工具消息。请求视图会用当前系统指令和工具说明替换旧系统消息中的动态内容。
若旧记录只有加载确认或压缩后缺少正文，模型需按 `name` 重读。
[新旧记录、重读与撤权测试](../tests/test_skill_delivery.py)

## 模型、上下文与诊断

### 运行配置与模型接入

[ProviderConfig](../src/agent_org/harness/model_providers/config.py) 校验端点、协议和模型条目。
[内置目录](../src/agent_org/harness/model_providers/builtin_catalog.py)提供已知模型的元数据。
调用方将端点、凭据、模型和协议等参数传给
[ProtocolModel](../src/agent_org/harness/model/protocol_model.py)。
它支持 `openai-completions`、`openai-responses` 和 `anthropic-messages`，通过
[协议模块](../src/agent_org/harness/model/protocols/)转换消息、工具调用、流式响应和送达回执。
模型实例持有当前步骤的工具、回调和目录绑定，并发 Worker 应分别使用模型实例。

**输入能力。** 通用 `ProtocolModel` 默认关闭图片和截图输入，构造时用 `images=True` 同时开启。
它不会自动采用目录或 `detect_api_capabilities` 的结果，也未启用 PDF、音频和视频输入。
[能力检查](../src/agent_org/harness/model/capabilities.py) · [历史附件处理](../src/agent_org/harness/model/base.py)

- 新附件随 `UserMessage` 传入。模型提供 `capabilities` 时，会话在追加用户消息前按文件名和类型检查。
  当前模型不支持的历史附件在请求视图中只保留名称、路径和类型，原历史不变。
- [附件转换](../src/agent_org/harness/model/user_attachments.py)会列出附件引用。
  `kind="image"` 的图片另从会话记录目录下的 `attachments/<id>.png` 读取，调用方须预先保存副本。
- [view_image](现有架构_工具使用说明.md#view_image) 检查已保存的 PNG/JPEG 截图，成功时返回逻辑路径。
  [构造模型请求](../src/agent_org/harness/model/screenshot_inputs.py)时再从 `screenshots/` 读取并编码。
  两次读取在绑定沙箱时均使用本代沙箱读取接口，未绑定时使用本地目录读取。

**工具发布。** 每个模型步骤重新生成[快照](../src/agent_org/harness/capabilities/tools/snapshot.py)，
可通过 `select_tools(step)` 缩小本步范围。`snapshot.model_tools()` 提供模型工具定义副本，
`snapshot.schemas()` 提供本地校验规则副本。`AgentLoop` 在初始化时安装并冻结扩展，
其中[用途扩展](../src/agent_org/harness/capabilities/tools/presentation.py)要求除 Skill 加载器外的工具
提供非空 `purpose`。直接调用适配器时按快照实际包含的扩展校验。
`strict_tools` 标志控制提示词和示例的严格格式，通用 `ProtocolModel` 不会自动启用严格传输。
[工具适配器](../src/agent_org/harness/capabilities/tools/adapter.py) · [参数编解码](../src/agent_org/harness/capabilities/tools/strict_codec.py) · [混合批次测试](../tests/test_internal_tools.py)

**重试与取消。** [模型流](../src/agent_org/harness/model/cancellable_stream.py)分别限制首个有效片段、
后续空闲和关闭等待时间。空片段不会重置等待期限。循环在可重试错误后关闭旧流，再按预算重试。
未完成的工具参数片段不会执行。已收到符合预期的结束标记后，即使因传输中断丢失用量尾帧，
也不会据此重新生成回复。[流重试策略](../src/agent_org/harness/model/stream_policy.py)
和工具格式纠错分别计数。同一工具在一批中有格式拒绝就累计一次，整批中该工具的调用
都通过格式校验才清零。达到上限时先记录回执再停止本次运行。
沙箱执行时的正常权限拒绝不计入格式纠错。[格式校验](../src/agent_org/harness/capabilities/tools/validation.py)

**上下文用量。** [usage_snapshot](../src/agent_org/harness/model/context_usage.py)
用最近一次有效的输入、输出 token 之和计算占用。窗口优先取环境变量 `PA_CONTEXT_WINDOW`，
其次取模型实例的 `context_window`，最后查内置表。用量有效但窗口未知时，状态为 `unknown`。
没有有效用量时不会产生新快照。默认会话使用消息历史，没有自动压缩策略。
若同一模型上次记录的状态为 `full`，默认循环在发出下一次模型请求前抛出 `ContextWindowFull`。

**可选上下文策略。** 调用方可用 `ContextPluginRegistry` 实例的 `discover()` 从已安装包的
`agent_org.contexts` 入口发现插件。`create` 校验配置及指定的版本后返回绑定。
调用方为新建或恢复的会话设置 `context_binding` 和 `context_policy`，策略的 `prepare` 整理请求视图。
声明手动压缩的策略还须实现 `compact`。执行退出后调用 `close_context()` 释放绑定资源。
[策略接口](../src/agent_org/harness/context/policy.py) · [插件注册与资源回收](../src/agent_org/harness/context/plugins.py)

**诊断与配置。** 调用方通过 `JsonlLogger(path, run_id=...)` 和 `bind_logger` 绑定单独的诊断文件，
按级别、记录大小和轮转预算写入。按 `model_request_id` 关联请求构造、响应建立和失败事件。
响应建立只说明请求已取得成功响应，正文可能还在传输。循环还将本回合首次发布及发生变化的
工具说明和定义记入 `tool-presentations-<日志文件名>`。恢复会话依赖会话 JSONL 和检查点。
[日志记录器](../src/agent_org/harness/log/recorder.py) · [模型请求事件](../src/agent_org/harness/model/request_log.py)

模型步数、重试、超时、输出 token、采样温度、工具并发、上下文预警、日志预算和 MCP 期限的
默认值见 [configuration.py](../src/agent_org/harness/configuration.py)。
后台命令的四类期限见[时间参数表](现有架构_Windows沙箱接入与验收.md#四类时间参数)。

### 共享适配器的隔离回放验收

**当前测试范围。** [固定报价回放](../tests/test_sandbox_harness.py)中的 `test_fixed_protocol_replay`
使用模拟 HTTP 响应，断言四个动作中首次合法三个、纠错一次、重复启动零次、完成一个任务、
共请求六次。耗时和字节数没有固定断言。[共享路径测试](../tests/test_shared_tools.py)
另行检查作用域、过期快照、回合互斥和三种协议的工具调用配对。

[Windows 双事项测试](../tests/test_sandbox_manager.py)中的 `test_quotes_and_minutes_restart`
使用沙箱文件写入模拟报价决定和纪要发送。报价等待审批时，纪要仍可保存草稿。
重启后测试显式挂载、恢复绑定并核对原报价决定，纪要模拟发送因自身审批被拒绝。
该用例没有覆盖 Router 自动派工或自动唤醒。

**历史数据。** 以下是提交 `c60d0fe` 收录的 2026-12-11 单次对照记录。旧版 Skill 目录查询和
工具定义已变化，这些数值仅描述当时的隔离负载，不能据此推断当前版本或真实模型的表现。

当时在同一台 Windows 主机和 Python 环境中，对照 `689e7f5` 与共享适配器。
两组使用相同权限、固定模型响应、四个业务动作和一次故意缺参，均完成任务。
两组首次合法数均为 3/4，各纠正一次，重复启动和权限拒绝均为零。
每组请求六次，请求体合计 47,027 字节，其中消息上下文 7,655 字节。
耗时依次为 0.439 秒和 0.469 秒。内存取自 `tracemalloc` 在回收临时对象后的单次读数。

| 同时建立三个模拟沙箱 Worker | v1.5 独占适配器 | v1.6.1 共享适配器 |
| --- | ---: | ---: |
| 公共工具累计注册数 | 30 | 10 |
| 建立第一个 Worker 后的 Python 跟踪内存增量 | 104,525 字节 | 135,005 字节 |
| 建立三个 Worker 后的 Python 跟踪内存增量 | 288,724 字节 | 183,609 字节 |
| 一个 Worker 的十个工具发布定义（含 `purpose`） | 7,579 字节 | 7,579 字节 |
| 三个线程合计执行 90 次本地 Skill 目录查询 | 969 次/秒 | 1,459 次/秒 |
