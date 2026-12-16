# 现有架构｜Harness 后台作业与交互

报价 Worker 调用 `wait_job` 等待命令时，纪要 Worker 可以使用它让出的执行名额。
报价命令仍占用后端作业名额。Harness 负责回合排队、短编号、通知和送达记录。
[Windows 沙箱](现有架构_Windows沙箱接入与验收.md)负责鉴权、审批和进程管理。
Router 当前只接入宿主启停，调用方负责选择 Worker 和发起回合。

```mermaid
flowchart TD
    C["ConversationSession"] -->|运行回合| L["AgentLoop"]
    L -->|本步快照与工具批次| A["共享 ToolAdapter"]
    L -->|登记沙箱回合| B["SandboxTools"]
    A -->|按 Worker 绑定派发沙箱调用| B
    B -->|排队与归还执行名额| Q["AgentScheduler"]
    B -->|带凭证调用| S["SandboxSession"]
    S -->|执行与查询作业| P["ProcessRuntime"]
    P -->|通知已订阅的绑定| B
    B -->|短编号与原调用结果| D["DeliveryLedger"]
    L -->|每次请求前| V["request_view"]
    V -->|经绑定复核作业状态| B
    V -->|按请求回执确认送达| D
```

## 接入 Worker

沿用[建立绑定](现有架构_Windows沙箱接入与验收.md#建立绑定)示例中的 `host` 和已挂载的 `state`。
调用方提供模型适配器 `model` 和新的会话记录路径 `journal`。

```python
from threading import Event

from agent_org.harness.session import ConversationSession

conversation = ConversationSession("核对报价并说明差异。", journal)
reply = conversation.run(
    "检查各家报价的税费口径。",
    model=model,
    adapter=host.tools,
    state=state,
    cancel_event=Event(),
)
```

同一宿主内的 Worker 共用 `host.tools`，分别持有自己的 [WorkerRuntime](../src/agent_org/harness/runtime.py)。
已有沙箱会话但尚未创建 Worker 时，先调用 `state = host.open_worker(session.binding.agent_id)`，
再调用 `state.attach_sandbox(manager, auth=session.session_id)`。一个活跃绑定只能由一个
Worker 接管中断与审批等待。后续回合复用同一个 `state` 和[会话](现有架构_Worker运行与恢复.md)。

## 执行名额与等待

[回合入口](../src/agent_org/harness/agent_loop/lifecycle.py)先保证每个 Worker 同时只有一个回合。
挂载沙箱的回合还会进入 [AgentScheduler](../src/agent_org/harness/sandbox_scheduler.py)。
同一进程按沙箱状态目录的绝对路径复用调度器。未挂载沙箱的回合及宿主在回合外的直接工具调用均不占用这组名额。

| 时点 | 调度行为 |
| --- | --- |
| 开始回合 | `READY` 队列按入队顺序分配 `MAX_ACTIVE_AGENTS` 个名额，取得名额后进入 `RUNNING`。 |
| 启动命令 | `powershell` 在 `yield_time_ms` 允许的前台等待期间仍占用 Agent 名额。前台返回后，作业可以继续运行。 |
| 等待作业 | `wait_job` 解析完作业编号后进入 `WAITING_TOOL`，暂时归还名额。后端等待期间无需轮询模型。 |
| 等待审批 | 运行中的回合等待审批答复时进入 `WAITING_APPROVAL` 并让出名额。若审批发生在 `wait_job` 内，维持外层的 `WAITING_TOOL`，不会重复归还。 |
| 等待结束 | 未取消的回合重新排到队尾，取得名额后继续。取消的回合跳过重新排队。让出名额期间，原 Worker 仍保有回合执行权。 |

`wait_job` 的 `any` 等任一作业进入终态，`all` 等全部作业进入终态。交互、静默、
异常、单次等待到期或中断也可能提前解除等待。判断执行结果时要逐项看 `jobs` 中的
`status`、`exit_code` 和 `process_group_exited`。`wait_timeout` 仅结束本次等待，
作业的 `timeout_ms` 仍然有效。后端另按 `MAX_RUNNING_JOBS` 与 `MAX_JOBS_PER_SESSION`
限制作业数。[四类时间参数](现有架构_Windows沙箱接入与验收.md#命令与作业) · [统一配置](../src/agent_org/harness/configuration.py)

## 工具快照与短编号

1. **发布与校验。** 每个模型步骤取得本 Worker 的工具快照和环境说明。模型协议完成参数转换后，
   [ToolAdapter.before_tool_batch](../src/agent_org/harness/capabilities/tools/adapter.py)
   根据本步快照校验调用，把格式错误的调用号交给 `AgentLoop` 统计纠错。只有仍有效且匹配工具定义的调用进入批次钩子。
2. **准备与派发。** [SandboxTools.prepare_batch](../src/agent_org/harness/sandbox_tools.py)
   在派发前固定同批写入的版本条件，并让同批等待共用已出现的静默代次。钩子准备失败时，
   受影响的调用按原调用号返回 `BATCH_PREPARATION_FAILED`。[派发器](../src/agent_org/harness/capabilities/tools/dispatcher.py)
   在执行前复核工具与绑定。权限为 `deny` 的工具仍可出现在快照中，执行时由沙箱拒绝。
   隔离边界无法核实时，相关工具从新快照撤下，旧快照也不能继续调用。
3. **转换编号。** [DeliveryLedger](../src/agent_org/harness/sandbox_delivery.py)
   按 Agent 和对象类型分别从 1 递增分配 `job_id` 和 `interaction_id`。报价和纪要各自可以有作业 1。
   解析时核对 Agent、类型、会话、绑定代次和有效标记。编号失效时返回 `UNKNOWN_REFERENCE`。
   重绑或重启后保留已分配的编号上限，旧编号只用于展示历史。

`read_job_output` 省略 `cursor` 时，以及 `wait_job` 返回各作业的输出时，均使用该作业已确认送达的
连续字符位置。stdout 和 stderr 共用这套位置。例如先确认区间 `[2, 4)`，默认游标仍为 0，
再确认 `[0, 2)` 后才前进到 4。已经随输出页送达的 `missing_range` 可跨过被缓存淘汰的区间。
仅含状态的通知不会推进游标。[输出分页](../src/agent_org/sandbox/process_output.py) · [工具与权限](现有架构_Windows沙箱接入与验收.md#沙箱工具与权限操作)

## 交互提醒与送达

**后台事件何时进入对话？** Harness 仅在 `command.control=allow` 时订阅作业事件并主动提醒。
`SandboxTools.event` 核对会话、代次和 Agent，把明确交互或静默事件对应的作业加入候选集，
收到终态事件后移除。普通 stdout/stderr 保持为程序输出。事件可以解除后端等待，
单独收到事件不会启动新回合。

**一次请求如何结算？**

1. [AgentLoop](../src/agent_org/harness/agent_loop/loop.py) 把整批工具结果写入历史，再按调用号序列登记一批。
   上下文策略整理历史后，每次流式请求尝试都通过 [receipt_scope](../src/agent_org/harness/sandbox_notifications.py)
   构造请求视图。新增消息依次为待送达的用户插话、续聊附加段和当前有效的作业提醒。
2. `request_view` 重新查询候选作业。本次请求保留的完整待确认工具页或续聊附加段已经显示同一交互或静默事件时，
   省去重复提醒。若原工具页显示静默，但请求前已有新输出，保留原页并补充“状态已更新”。
3. SDK 建立响应后，按[实际请求的协议回执](../src/agent_org/harness/model/protocols/receipts.py)
   核对调用号与完整工具 JSON，按新增文本及出现次数确认插话和通知。只有匹配的内容才更新文件读取观测、
   输出游标或提醒记录。工具本地返回、日志落盘或只有摘要均不足以确认送达。流式回复此时可能尚未结束。

**何时再次提醒？** 同一交互仍为 `waiting_input` 时，从上次送达起按
`INTERACTION_REMINDER_INTERVAL_ROUNDS` 个完整工具批次计算间隔。静默提醒按作业和输出代次去重，
新增输出使旧代次失效。模型调用 `write_stdin` 时需要 `job_id`、`input` 和 `purpose`，
可用 `interaction_id` 限定要回答的明确交互。输入权限由 `command.input` 单独控制。
`input_status=submitted` 表示已提交，后端仍可要求重答。
遇到 `INPUT_STATE_UNKNOWN` 须先核实，避免重复提交。[进程交互](../src/agent_org/sandbox/processes.py)

## 暂停后的续聊投递

| 宿主操作 | 当前回合与作业 | 后续处理 |
| --- | --- | --- |
| `conversation.interject(text)` | 按 Agent、项目和事项保存插话，解除当前前台作业等待。保留后台进程和在途模型流。 | 下一次请求带上插话。插话本身不批准操作，也不恢复暂停的绑定。 |
| `conversation.pause()` | 停止新准入，打断回合和前台等待，取消待答审批，保留已启动作业。 | 若返回 `pausing`，等待在途操作退出后再核实至 `paused`。改权时按[重绑流程](现有架构_Windows沙箱接入与验收.md#暂停重绑与恢复)关闭旧代并挂回新代。 |
| `host.close()` | 停止并核实旧进程组，保留可恢复的绑定记录。 | 重启后从同一状态目录取回已核实的暂停绑定，重建 Worker、挂载原会话并恢复对话记录。旧作业和交互编号失效。 |

重启时用 `ConversationSession.restore(prompt, journal, adapter=host.tools, state=state)`
将原系统提示词和会话记录关联到已挂载的 Worker。用户明确恢复后，
调用 `conversation.resume(adapter=host.tools)` 重新开放准入，
再调用 `conversation.run(...)` 发起续聊。结束事项时用 `host.close_worker(state)`
关闭该 Worker 及本宿主管理的绑定。外部管理器的绑定由调用方关闭。

**原调用与附加段分别处理。** [ConversationSession](../src/agent_org/harness/session.py)
按原调用号补齐缺失的工具消息，先查 Harness 保存的结果，再按绑定归属核对后端回执。
无法核实的旧绑定操作保留 `state_unknown`，恢复过程不会重新启动命令或提交输入。
原生协议中每个调用只配对一次。

[送达台账](../src/agent_org/harness/sandbox_delivery.py)为待补送的 `powershell` 和 `wait_job`
保留公开结果正文。续聊时在本次用户输入之后以独立的 `UserMessage` 追加“宿主附加的原工具结果”。
仍在原绑定且允许控制时，可并列展示原调用返回时和本次查询时的状态。旧绑定或重启前的作业
仅展示历史和能核实的终态。收到附加段的传输确认后清除补送标记。

## 验收场景

下表列出隔离测试的核对范围。测试中的模型响应来自固定回放。

| 场景 | 测试断言与边界 |
| --- | --- |
| 报价等待审批，纪要写草稿 | [双事项重启测试](../tests/test_sandbox_manager.py)直接调用宿主工具。报价等待批准写入“统一含税”时，纪要可写草稿。重启并显式恢复后，原调用号取回报价结果，无需再次审批。纪要模拟发送单独被拒，未实际发送。 |
| 只有一个 Agent 名额 | [调度回放](../tests/test_sandbox_harness.py)让报价进入 `WAITING_TOOL`，纪要完成一个模型回合。报价收到插话后继续，原作业仍运行。 |
| 快照、写入条件与权限 | [批次钩子测试](../tests/test_shared_tools.py)核对准备失败和撤权。[沙箱回放](../tests/test_sandbox_harness.py)核对参数拒绝、只读拒绝、读取确认及同批写入使用原版本。 |
| 跳页、暂停、重绑与重启 | [编号和投递回放](../tests/test_sandbox_harness.py)核对跨 Agent 隔离、乱序确认、截断内容不推进游标、原启动只执行一次，以及旧编号失效和历史补送。 |
| 后台交互与静默 | [通知回放](../tests/test_sandbox_harness.py)核对重复提醒间隔和过期静默。[Windows 原生联调](../tests/test_sandbox_harness_native.py)使用 PowerShell、临时 PSHost 程序集和离线模型，核对一次提醒、答复输出及同一静默事件只解除一次等待。 |

**历史回放数据。** `14c60eb` 记录了以 `3ac016f` 为基线的迁移对照。迁移前后使用相同的可写绑定和模拟模型，各运行三次。
四个报价动作中三个首次参数合法。首次启动故意漏掉 `timeout_ms`，修正一次后完成，重复启动和权限拒绝均为零。
每次六个请求的 UTF-8 消息合计 8,147 字节，含工具定义的 HTTP 正文合计 47,519 字节。
迁移前后耗时中位数分别为 0.495 秒和 0.516 秒。
[当前固定回放](../tests/test_sandbox_harness.py)断言动作数、首次合法数、纠错数、重复启动数、任务完成和请求数。
历史耗时和字节数只用于追溯，真实模型的选工具效果需另行评估。
