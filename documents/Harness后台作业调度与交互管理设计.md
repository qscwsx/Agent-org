# Harness 后台作业调度与交互管理

一个 Worker 等待作业或审批时，其他 Worker 可以继续使用空出的 Agent 执行名额。Harness 管理回合排队、模型可见的编号、通知和回执。作业是否还在运行、权限是否有效和进程组是否退出，以 [Windows 沙箱后端](Windows沙箱接入与验收.md)返回的事实为准。

![用户、Router、Worker、Harness 与进程后端的职责](assets/command-jobs/architecture.png)

## 接入 Worker

宿主使用已经建立的 `SandboxSession` 创建专属适配器，再交给 `ConversationSession.run`。一个活跃绑定只能由一个适配器接管中断与审批等待。入站 MCP 使用独立绑定，发布方式见[工具使用说明](工具使用说明.md#从宿主发布)。

```python
from threading import Event

from agent_org.harness.tools.adapter import ToolAdapter

adapter = ToolAdapter()
adapter.bind_sandbox(session)
reply = conversation.run(
    "继续核对报价。",
    model=model,
    adapter=adapter,
    cancel_event=Event(),
)
```

示例中的 `conversation`、`model` 来自[Worker 会话](Worker运行与恢复.md)，`session` 来自[建立绑定](Windows沙箱接入与验收.md#建立绑定)。宿主使用同一适配器继续该 Worker 的后续回合。销毁时调用 `adapter.close()` 关闭相应工具会话；如需保留绑定以便宿主重启，则先按[后端的重启流程](Windows沙箱接入与验收.md#暂停重绑与恢复)处理。

## 执行名额与等待

| 时点 | Harness 的行为 |
| --- | --- |
| 回合开始 | 同一状态目录复用一个 `AgentScheduler`。每个 Agent 同时只有一个回合，`READY` 队列按先后顺序取得 `MAX_ACTIVE_AGENTS` 名额并进入 `RUNNING`。 |
| 等作业或审批 | `wait_job` 进入 `WAITING_TOOL`，待答审批进入 `WAITING_APPROVAL`。两者均暂时归还 Agent 名额；运行中的进程继续占后端作业名额。等待期间无需轮询模型。 |
| 条件满足 | 后端返回完成、交互、静默、单次等待到期或中断等原因。仍需执行且未被取消的回合重新排队，获得名额后处理原调用的结果。 |
| 用户插话 | 宿主调用 `conversation.interject(text)` 将补充保存到所属 Agent，并解除前台等待。确认暂停和恢复由用户另行发起。 |

调度器按回合分配名额，宿主直接调用或入站 MCP 调用不会占用模型回合名额。作业并发及四类时间参数见[后端的命令与作业](Windows沙箱接入与验收.md#命令与作业)。[调度器实现](../src/agent_org/harness/sandbox_scheduler.py) · [统一运行配置](../src/agent_org/harness/configuration.py)

## 工具快照与短编号

- `SandboxTools` 读取本轮生效权限，只把获准且启用的工具加入快照。执行时再次核对可用性；旧快照失去权限后不能继续派发。同一批有写文件调用时，适配器在派发前固定各次写入的预期版本。[模型工具绑定](../src/agent_org/harness/sandbox_tools.py) · [快照和派发](../src/agent_org/harness/tools/adapter.py)
- 作业和明确交互分别分配从 1 开始的短整数。两个 Agent 可以各自有作业 1。映射保留内部标识、会话与代次；使用短编号前核对归属，失效编号返回 `UNKNOWN_REFERENCE`。同一历史的编号单调递增，旧代次的历史回执仍可展示。[编号与送达台账](../src/agent_org/harness/sandbox_delivery.py)
- 省略 `read_job_output` 的 `cursor` 时，从该 Agent 上次确认收到的连续位置读取。工具函数返回只表示本地执行结束，带有输出的回执还须得到传输确认。工具名、业务字段和结果见[沙箱工具与权限操作表](Windows沙箱接入与验收.md#沙箱工具与权限操作)。

## 交互提醒与送达

1. **登记候选。** 启用 `command.control=allow` 的绑定订阅作业事件，按会话、代次和 Agent 核对来源。明确交互及静默事件加入候选，作业结束时移除。普通 stdout/stderr 仍是程序输出。
2. **构造下一次请求。** `AgentLoop` 在整批工具完成后登记批次；上下文策略准备好本次模型历史后，`receipt_scope` 重新查询候选状态。若本次请求已有工具结果完整展示同一交互或静默事件，就跳过重复提醒。后台新提示作为宿主通知加入，保留原调用的工具结果。[回合循环](../src/agent_org/harness/agent_loop/loop.py) · [通知与请求视图](../src/agent_org/harness/sandbox_notifications.py)
3. **确认送达。** 模型传输建立响应后，按实际请求的回执核对工具调用 ID、结果内容和新增消息，再推进文件观测、连续输出游标及通知状态。发送未获确认时保留待投递项。入站 MCP 在对应 stdio 回复成功刷出后确认结构化结果。[协议回执](../src/agent_org/harness/model/protocols/receipts.py) · [MCP 回复确认](../src/agent_org/harness/mcp/server.py)
4. **再次提醒。** 明确交互仍待答时，按完整工具批次数及 `INTERACTION_REMINDER_INTERVAL_ROUNDS` 再提醒。输入已提交时停止重复提示，后端确认或产生新请求后更新。静默事件按作业和输出代次去重；实际请求前出现了新输出，先前的静默提醒随之失效。

## 暂停后的续聊投递

用户暂停时，Harness 解除前台等待，保存原调用号、作业回执和待交付状态。续聊时先交付用户本次输入，再附上原工具结果。若作业在暂停期间结束，附加段可以同时说明原调用返回时和本次核实的状态；跨代次恢复时，旧作业只作为历史展示。协议历史中每个原调用只配对一次。重启后按原调用账本补齐回执，避免重启命令或再次提交输入。[对话恢复](../src/agent_org/harness/session.py) · [回执与编号持久化](../src/agent_org/harness/sandbox_delivery.py)

权限变更由宿主在后端确认主动暂停后发起。获得新绑定后，用 `adapter.bind_sandbox(review)` 替换已关闭的旧绑定；用户明确恢复后调用 `conversation.resume(adapter=adapter)`。普通等待可被作业事件解除，主动暂停须由宿主处理用户的恢复决定。[绑定状态与重绑](Windows沙箱接入与验收.md#暂停重绑与恢复)

## 验收场景

| 场景 | 核对结果 |
| --- | --- |
| 报价 Worker 等选择税费口径，纪要 Worker 同时写草稿 | 报价等待期间纪要可继续。宿主重启后，同一报价操作从已保存记录恢复；纪要模拟发送仍按自己的授权处理。[双事项回归](../tests/test_sandbox_manager.py) |
| 执行名额已满时等待、插话或恢复 | 等待释放 Agent 名额，插话到达正确的 Worker，续聊先收到用户输入，原启动只结算一次。[调度与恢复回放](../tests/test_sandbox_harness.py) |
| 两个 Agent 都有作业 1，输出分页或回执延迟 | 只能使用本 Agent 的短编号，游标按实际送达的连续区间推进。重绑和重启后旧编号不能操作新作业。[映射与投递回放](../tests/test_sandbox_harness.py) |
| 后台出现明确交互，或静默提示发出前已有新输出 | 在请求中核对提示次数，保留可答的交互编号，撤销过时的静默提醒。[原生 PSHost 联调](../tests/test_sandbox_harness_native.py) · [通知与固定协议回放](../tests/test_sandbox_harness.py) |

固定协议回放用模拟模型完成读取报价、条件保存、启动检查和续读输出四个动作。首次启动故意缺少硬期限，四个动作中三个首次参数合法，修正一次后完成，重复启动为零。此前一次测量中，六个模拟请求的 UTF-8 消息合计 8,147 字节，含工具定义的 HTTP 正文合计 47,519 字节，端到端约 0.52 秒。该组数据用于比较协议开销；真实模型的参数质量和完成率需按固定任务与权限另行评估。[回放入口与断言](../tests/test_sandbox_harness.py)
