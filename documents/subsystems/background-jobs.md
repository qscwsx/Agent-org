# Harness 后台作业与交互

报价 Worker 调用 `wait_job` 等待命令时，纪要 Worker 可以使用它让出的执行名额。报价命令仍占用后端作业名额。Harness 负责回合排队、短编号、通知和送达记录。[Windows 沙箱](windows-sandbox.md)负责鉴权、审批和进程管理。

```mermaid
flowchart TD
    C["ConversationSession"] -->|运行回合| L["AgentLoop"]
    L -->|本步快照与工具批次| A["WorkerTools"]
    L -->|登记沙箱回合| B["SandboxTools"]
    A -->|按调用号准备| B
    A -->|通过准入| T["ToolAdapter"]
    T -->|转交业务参数和本次凭证| U["具体工具"]
    U -->|访问所属会话| B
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

以下接入片段沿用[建立绑定](windows-sandbox.md#建立绑定)示例中的 `host` 和已挂载的 `state`。调用方提供模型适配器 `model` 和新的会话记录路径 `journal`。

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

一个活跃绑定只能由一个 Worker 接管中断与审批等待。后续回合复用同一个 `state` 和[会话](worker.md)。

## 执行名额与等待

[回合入口](../../src/agent_org/harness/agent_loop/lifecycle.py)先保证每个 Worker 同时只有一个回合。挂载沙箱的回合还会进入 [AgentScheduler](../../src/agent_org/harness/sandbox_scheduler.py)。同一进程按沙箱状态目录的绝对路径复用调度器。未挂载沙箱的回合及宿主在回合外的直接工具调用均不占用这组名额。

Worker 的沙箱钩子只标记本代挂载。准备批次时在作用域内确认挂载仍有效，再取得本批后端入口。沙箱只保存当前回合的取消和唤醒事件。每个活动沙箱回合由上层创建一个等待线程，在中断时通知模型流和工具调用，回合退出时唤醒并回收该线程。沙箱后端不保存 AgentLoop 或作用域撤销回调。

| 时点 | 调度行为 |
| --- | --- |
| 开始回合 | `READY` 队列按入队顺序分配 `MAX_ACTIVE_AGENTS` 个名额，取得名额后进入 `RUNNING`。 |
| 启动命令 | `powershell` 在 `yield_time_ms` 允许的前台等待期间仍占用 Agent 名额。前台返回后，作业可以继续运行。 |
| 等待作业 | `wait_job` 解析完作业编号后进入 `WAITING_TOOL`，暂时归还名额。后端等待期间无需轮询模型。 |
| 等待审批 | 运行中的回合等待审批答复时进入 `WAITING_APPROVAL` 并让出名额。若审批发生在 `wait_job` 内，维持外层的 `WAITING_TOOL`，不会重复归还。 |
| 等待结束 | 未取消的回合重新排到队尾，取得名额后继续。取消的回合跳过重新排队。让出名额期间，原 Worker 仍保有回合执行权。 |

`wait_job` 的 `any` 等任一作业进入终态，`all` 等全部作业进入终态。交互、静默、异常、单次等待到期或中断也可能提前解除等待。判断执行结果时要逐项看 `jobs` 中的 `status`、`exit_code` 和 `process_group_exited`。`wait_timeout` 仅结束本次等待，作业的 `timeout_ms` 仍然有效。后端另按 `MAX_RUNNING_JOBS` 与 `MAX_JOBS_PER_SESSION` 限制作业数。[四类时间参数](windows-sandbox.md#四类时间参数) · [统一配置](../../src/agent_org/harness/configuration.py)

## 工具快照与短编号

1. **发布与校验。** [宿主入口](tool-adapter.md#一次工具调用如何完成)按本步快照校验调用，仅将通过校验、仍有效且匹配工具定义的调用交给沙箱钩子。
2. **准备与派发。** [SandboxTools.prepare_batch](../../src/agent_org/harness/sandbox_tools.py) 在派发前用各次写入的凭证固定同批版本条件，并让同批等待共用已出现的静默代次。钩子准备失败时，受影响的调用按原调用号返回 `BATCH_PREPARATION_FAILED`。[单项入口](../../src/agent_org/harness/sandbox_tools.py)只在本次调用内有效。若冻结某项写入条件时捕获 `SandboxError`，该入口向对应调用返回具体错误并跳过后端执行。[工具作用域](../../src/agent_org/harness/tool_scope.py)在执行前复核注册身份和步骤。工具可见性不随沙箱权限变化，无法核实隔离边界时由沙箱拒绝操作。
3. **转换编号。** [DeliveryLedger](../../src/agent_org/harness/sandbox_delivery.py) 按 Agent 和对象类型分别从 1 递增分配 `job_id` 和 `interaction_id`。报价和纪要各自可以有作业 1。解析时核对 Agent、类型、会话、绑定代次和有效标记。编号失效时返回 `UNKNOWN_REFERENCE`。重绑或重启后保留已分配的编号上限，旧编号只用于展示历史。

`read_job_output` 省略 `cursor` 时，以及 `wait_job` 返回各作业的输出时，均使用该作业已确认送达的连续字符位置。stdout 和 stderr 共用这套位置。例如先确认区间 `[2, 4)`，默认游标仍为 0，再确认 `[0, 2)` 后才前进到 4。已经随输出页送达的 `missing_range` 可跨过被缓存淘汰的区间。仅含状态的通知不会推进游标。[输出分页](../../src/agent_org/sandbox/process_output.py) · [工具与权限](windows-sandbox.md#沙箱工具与权限操作)

## 交互提醒与送达

**后台事件何时进入对话？** Harness 仅在 `command.control=allow` 时订阅作业事件并主动提醒。`SandboxTools.event` 核对会话、代次和 Agent，把明确交互或静默事件对应的作业加入候选集，收到终态事件后移除。普通 stdout/stderr 保持为程序输出。事件可以解除后端等待，单独收到事件不会启动新回合。

**一次请求如何结算？**

1. [AgentLoop](../../src/agent_org/harness/agent_loop/loop.py) 把整批工具结果写入历史，再按调用号序列登记一批。上下文策略整理历史后，每次流式请求尝试都通过 [receipt_scope](../../src/agent_org/harness/sandbox_notifications.py) 构造请求视图。新增消息依次为待送达的用户插话、续聊附加段和当前有效的作业提醒。
2. `request_view` 重新查询候选作业。本次请求保留的完整待确认工具页或续聊附加段已经显示同一交互或静默事件时，省去重复提醒。若原工具页显示静默，但请求前已有新输出，保留原页并补充“状态已更新”。
3. SDK 建立响应后，按[实际请求的协议回执](../../src/agent_org/harness/model/protocols/receipts.py) 核对调用号与完整工具 JSON，按新增文本及出现次数确认插话和通知。只有匹配的内容才更新文件读取观测、输出游标或提醒记录。工具本地返回、日志落盘或只有摘要均不足以确认送达。流式回复此时可能尚未结束。

**何时再次提醒？** 同一交互仍为 `waiting_input` 时，从上次送达起按 `INTERACTION_REMINDER_INTERVAL_ROUNDS` 个完整工具批次计算间隔。静默提醒按作业和输出代次去重，新增输出使旧代次失效。模型调用 `write_stdin` 时需要 `job_id`、`input` 和 `purpose`，可用 `interaction_id` 限定要回答的明确交互。输入权限由 `command.input` 单独控制。`input_status=submitted` 表示已提交，后端仍可要求重答。遇到 `INPUT_STATE_UNKNOWN` 须先核实，避免重复提交。[进程交互](../../src/agent_org/sandbox/processes.py)

## 暂停后的续聊投递

[投递台账](../../src/agent_org/harness/sandbox_delivery.py)用 `tool` 记录外层工具名，用 `action` 记录沙箱实际执行的操作。回执用原工具名与调用号配对，启动、等待和读取确认按操作识别。旧台账的动作与工具同名，打开或重启时自动补齐。相同会话中用同一调用号切换工具或动作会收到 `REQUEST_CONFLICT`。

| 宿主操作 | 当前回合与作业 | 后续处理 |
| --- | --- | --- |
| `conversation.interject(text)` | 按 Agent、项目和事项保存插话，解除当前前台作业等待。保留后台进程和在途模型流。 | 下一次请求带上插话。插话本身不批准操作，也不恢复暂停的绑定。 |
| `conversation.pause()` | 停止新准入，打断回合和前台等待，取消待答审批，保留已启动作业。 | 若返回 `pausing`，等待在途操作退出后再核实至 `paused`。改权时按[重绑流程](windows-sandbox.md#暂停重绑与恢复)关闭旧代并挂回新代。 |
| `host.close()` | 停止并核实旧进程组，保留可恢复的绑定记录。 | 重启后从同一状态目录取回已核实的暂停绑定，重建 Worker、挂载原会话并恢复对话记录。旧作业和交互编号失效。 |

重启时用 `ConversationSession.restore(prompt, journal, adapter=host.tools, state=state)` 将原系统提示词和会话记录关联到已挂载的 Worker。用户明确恢复后，调用 `conversation.resume(adapter=host.tools)` 重新开放准入，再调用 `conversation.run(...)` 发起续聊。结束事项时用 `host.close_worker(state)` 关闭该 Worker 及本宿主管理的绑定。外部管理器的绑定由调用方关闭。

**恢复只投递最终业务结果。** [ConversationSession](../../src/agent_org/harness/session.py) 按原调用号补齐缺失的工具消息。沙箱操作回执用于核对执行状态和防止重复执行。工具函数和扩展返回后，框架才登记模型可见的业务回执。若正文已清理、旧台账无法证明结果经过业务处理，或进程在工具返回前中断，只返回可核实的状态。恢复不会重发命令或将操作正文作为业务结果。

[送达台账](../../src/agent_org/harness/sandbox_delivery.py)分别保存操作摘要和业务摘要，按业务摘要确认送达。待补送的 `powershell` 和 `wait_job` 另存最终业务正文，续聊时可作为独立的 `UserMessage` 追加。只有完整转交操作结果的工具才会触发状态补查、文件版本确认和输出游标推进。经过过滤的结果即使含有 `job_id`，也不能据此附加作业输出。确认附加段送达后清除补送标记和暂存正文。

等待、提醒、输出送达及重启场景见[会话与后台作业测试](../../tests/README.md#会话与后台作业)。
