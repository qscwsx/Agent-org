# Worker 运行与恢复

[Host](宿主启动与生命周期.md) 创建一个[能力管理器](../src/agent_org/harness/capabilities/manager.py)，让多个 Worker 共享工具适配器。
宿主另外提供执行身份、系统指令、会话记录路径和模型。[ConversationSession](../src/agent_org/harness/session.py)
管理对话历史和恢复。调用 `run` 时，[AgentLoop](../src/agent_org/harness/agent_loop/loop.py)
驱动本轮模型请求和工具执行，直到返回助手消息、中断或失败。

## 运行时、工具作用域与历史

`host.open_worker(worker_id)` 返回一份 [WorkerRuntime](../src/agent_org/harness/runtime.py)，
即当前进程中一个 Worker 的运行状态。打开这份状态不会调用模型或启动任务。
它持有插件、Skill 和服务的会话状态，`state.scope` 只维护[工具调用约束](../src/agent_org/harness/capabilities/tools/scope.py)。
工具适配器仍导出 `WorkerToolState` 作为该类型的别名。直接使用工具时可传入 `state.scope`，参见[迁移指南](工具适配器职责与迁移.md)。

同一个运行域内，[历史路径索引](../src/agent_org/harness/context/history.py)为每个活跃 Worker 登记一份独占日志。首次执行前 `ConversationSession` 先保存包含归属的检查点，恢复后在取得执行权时核对日志长度和检查点版本。若提示会话已有更新，应丢弃旧实例并重新恢复。已有的无身份历史由宿主按原路径核实归属后续接。单进程检查不提供跨进程文件锁。

同一批工具的结果先写入会话记录，再发出 `tool_end`。外部回调在会话锁之外接收输出副本。即使回调异常终止本轮执行，已记录的工具结果仍应按原编号恢复。

## 开始和继续一段对话

下例中的 `model` 是宿主配置好的模型适配器，`journal` 是该 Worker 独占的 JSONL 文件路径。宿主应先安装[运行依赖](../src/agent_org/harness/requirements.txt)，并将项目的 `src` 加入 `PYTHONPATH`。

```python
from threading import Event

from agent_org.harness.session import ConversationSession
from agent_org.host import Host

# 宿主启动时创建一次。不同事项在同一对象上打开各自的作用域。
with Host() as host:
    adapter = host.tools
    state = host.open_worker('quote-1')
    conversation = ConversationSession("核对报价并说明差异。", journal)
    reply = conversation.run(
        "先列出待核对的字段。",
        model=model,
        adapter=adapter,
        state=state,
        cancel_event=Event(),
    )
    # 示例中的事项已结束。需要跨重启保留沙箱绑定时，仅退出宿主上下文。
    host.close_worker(state)
```

- **续聊与重启。** 同一进程中继续调用同一实例的 `run`。重启后用 `ConversationSession.restore(prompt, journal, adapter=adapter, state=state)` 读取同名的 `.checkpoint.json` 和其后追加的完整 JSONL 记录。宿主用原 Worker ID 打开状态，重新应用工具、MCP 和沙箱授权。检查点保存 Worker ID、消息、已加载 Skill 的 ID、用量及事项身份。旧检查点依据原沙箱归属和宿主提供的记录路径恢复。[记录恢复](../src/agent_org/harness/context/recovery.py)
- **恢复已读 Skill。** 宿主重新应用工具选择，只恢复仍获准的 Skill。新版会话从原工具消息续接正文。旧记录仍可用此前的 query 字段识别已读技能。新调用仅传 name，旧会话缺少正文时也按新格式重读。[Skill 读取](工具使用说明.md#skill) · [恢复回归](../tests/test_skill_delivery.py)
- **恢复沙箱与 MCP 调用。** 若有沙箱历史，须提供对应 Agent 和事项的有效绑定。缺失的沙箱工具回执按原调用核对。第三方 MCP 调用有回执时沿用原结果，缺少回执时按原调用号报告结果未知。恢复连接后可用已授权的查询工具核实。[沙箱绑定恢复](Windows沙箱接入与验收.md#暂停重绑与恢复) · [MCP 故障处理](MCP客户端接入方案.md#首版范围与故障处理)
- **回合控制。** `run(..., on_event=callback)` 可观察用量和工具起止。`request_cancel()` 中断当前执行。同一会话的回合和 `run_maintenance` 共用执行锁。已绑定沙箱时，宿主另可用 `interject(text)` 投递用户补充，用 `pause()` 和 `resume()` 控制暂停与恢复。[会话实现](../src/agent_org/harness/session.py)

## 模型、上下文与诊断

### 共享适配器的隔离回放验收

2026-12-11 在同一台 Windows 主机、同一 Python 环境中，对照提交 `689e7f5` 和共享适配器。固定报价回放使用相同的模型响应、权限、四个业务动作和一处有意缺参。两个版本都完成了任务，首次参数合法数均为 3/4，各纠正一次，重复启动数和权限拒绝数均为 0。两次均发出 6 个模型请求，请求体合计 47,027 字节，其中消息上下文 7,655 字节。单次回放耗时分别为 0.439 秒和 0.469 秒。[固定回放](../tests/test_sandbox_harness.py) · [共享路径回归](../tests/test_shared_tools.py)

| 同时建立三个模拟沙箱 Worker | v1.5 独占适配器 | v1.6.1 共享适配器 |
| --- | ---: | ---: |
| 公共工具累计注册数 | 30 | 10 |
| 建立第一个 Worker 后的 Python 跟踪内存增量 | 104,525 字节 | 135,005 字节 |
| 建立三个 Worker 后的 Python 跟踪内存增量 | 288,724 字节 | 183,609 字节 |
| 一个 Worker 的十个工具发布定义（含 `purpose`） | 7,579 字节 | 7,579 字节 |
| 三个线程合计执行 90 次本地 Skill 目录查询 | 969 次/秒 | 1,459 次/秒 |

内存取自 `tracemalloc` 在回收临时对象后的单次读数。耗时和吞吐量只描述本次隔离负载。权限拒绝在独立用例中核对；Windows 双事项用例验证报价等待审批期间纪要可继续、重启后原报价决定可核实、模拟发送仍由纪要自己的授权决定。[Windows 双事项验收](../tests/test_sandbox_manager.py)

### 运行配置与模型接入

| 宿主要配置什么 | 实现与边界 |
| --- | --- |
| 模型端点和能力 | `ProviderConfig` 校验端点、协议和模型条目，内置目录提供已知模型的能力元数据。`ProtocolModel` 接受宿主解析出的模型与凭据，支持 `openai-completions`、`openai-responses`、`anthropic-messages`。三种协议各自转换消息、工具调用、流式结果和送达回执。[提供商配置](../src/agent_org/harness/model_providers/config.py) · [内置目录](../src/agent_org/harness/model_providers/builtin_catalog.py) · [模型入口](../src/agent_org/harness/model/protocol_model.py) · [协议实现](../src/agent_org/harness/model/protocols/) |
| 附件与截图 | 用户附件随 `UserMessage` 传入。回合先检查附件类型与模型能力，再绑定记录目录下的 `attachments/` 与 `screenshots/`。上传时保存的图片副本仍可在原对话中使用。截图工具返回逻辑路径，支持图像输入的模型在构造请求时使用本代沙箱凭证读取截图。[能力检查](../src/agent_org/harness/model/capabilities.py) · [附件转换](../src/agent_org/harness/model/user_attachments.py) · [截图工具](工具使用说明.md#view_image) |
| 上下文策略 | 普通会话默认使用消息历史。宿主可用 `ContextPluginRegistry.discover()` 从已安装包的 `agent_org.contexts` 入口发现插件，`create` 校验版本与配置并生成绑定。由宿主给会话设置 `context_binding` 和 `context_policy`。插件的 `prepare` 整理本次请求视图，声明手动压缩能力的插件还须实现 `compact`。具体压缩和检索策略由插件提供。[策略接口](../src/agent_org/harness/context/policy.py) · [插件注册与资源回收](../src/agent_org/harness/context/plugins.py) |
| 诊断日志 | 宿主用 `JsonlLogger(path, run_id=...)` 和 `bind_logger` 绑定单独的诊断文件，按级别、记录大小和轮转预算写入。排查模型故障时，可按请求 ID 区分构造请求、建立响应和流失败。恢复对话使用上面的会话记录与检查点。[日志记录器](../src/agent_org/harness/log/recorder.py) · [模型请求事件](../src/agent_org/harness/model/request_log.py) |
| 运行参数 | 模型轮数、重试与流超时、输出 token、工具并发、上下文预警、日志预算和 MCP 期限集中在 [configuration.py](../src/agent_org/harness/configuration.py)。后台命令的四类期限另见[时间参数表](Windows沙箱接入与验收.md#四类时间参数)。 |

流式请求分别限制等待首个片段、后续片段空闲和关闭的时间。`usage_snapshot` 根据最近一次请求的供应商用量和已知模型窗口计算占用；窗口未知时返回 `unknown`。需要排查中断或上下文告警时，可查看对应模块。[流执行与取消](../src/agent_org/harness/model/cancellable_stream.py) · [流重试策略](../src/agent_org/harness/model/stream_policy.py) · [上下文用量](../src/agent_org/harness/model/context_usage.py)

工具集按每一步生成快照。`adapter.snapshot(state=state).schemas()` 包含取快照时已安装的工具扩展。技能加载工具只接收 `name`，其他工具仍使用 `purpose`。如模型启用了严格传输，另需核对编码后的模型请求。[工具适配器](../src/agent_org/harness/capabilities/tools/adapter.py) · [严格参数编解码](../src/agent_org/harness/capabilities/tools/strict_codec.py) · [Worker 工具 Schema 回归](../tests/test_internal_tools.py)
