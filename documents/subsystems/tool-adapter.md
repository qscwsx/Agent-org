# 工具适配器与调用流程

[宿主](host.md)通过 `host.tools` 提供共享的 [ToolAdapter](../../src/agent_org/harness/capabilities/tools/adapter.py)。调用方显式指定 Worker，使用发起请求时的快照完成校验和派发。私有工具注册、开关、用途字段和批次处理器的接入见[工具使用说明](tool-usage.md)。

## 一次工具调用如何完成

| 阶段 | 负责的代码 | 行为 |
| --- | --- | --- |
| 发布本步工具 | [AgentLoop.run](../../src/agent_org/harness/agent_loop/loop.py) → [ToolAdapter.snapshot](../../src/agent_org/harness/capabilities/tools/adapter.py) → [ToolScope.snapshot](../../src/agent_org/harness/capabilities/tools/scope.py) | 按 Worker 当前可用范围和本步选择构建快照，固定函数、绑定、钩子、说明数据及两套 Schema。 |
| 接收模型调用 | [AgentLoop.run](../../src/agent_org/harness/agent_loop/loop.py) · [ModelAdapter._parse_tool_arguments](../../src/agent_org/harness/model/base.py) | 按调用序号拼接模型输出。ID 和名称须非空，同批 ID 须唯一，标识错误会抛出 `ValueError`。解析失败或参数不是 JSON 对象时保留原参数字符串，模型提供规范化方法时再调用它。 |
| 校验与准备 | [ToolAdapter.before_tool_batch](../../src/agent_org/harness/capabilities/tools/adapter.py) | 核对作用域与快照归属，复制调用，复查对象和 ID。对名称为字符串的调用逐项校验。只将校验通过、当前函数与快照一致且工具定义 ID 匹配的调用交给相应的批次钩子。 |
| 逐项执行 | [dispatch_batch](../../src/agent_org/harness/capabilities/tools/dispatcher.py) · [InputExtension.dispatch](../../src/agent_org/harness/capabilities/tools/extensions.py) | 复核撤权、取消、步骤和绑定，登记在途调用。进入调用上下文，扩展复查并取出扩展字段，再调用业务函数。沙箱和 MCP 在各自入口复核操作资格。 |
| 返回结果 | [dispatch_batch](../../src/agent_org/harness/capabilities/tools/dispatcher.py) → [AgentLoop.run](../../src/agent_org/harness/agent_loop/loop.py) | 按输入顺序返回带原调用 ID 的 `ToolMessage`。循环按 `invalid_ids` 统计纠错，经生命周期回调处理后，先写整批回执，再发出 `tool_end` 事件。 |

同批中一个调用缺参，其他合法调用仍可执行。批次本身的身份错误会中止整批，例如空白或重复的调用 ID 会引发 `ValueError`，跨 Worker 使用快照会报 `TOOL_SNAPSHOT_OWNER_MISMATCH`。

| 情况 | 返回或抛出的结果 | 计入格式纠错 |
| --- | --- | --- |
| 未发布的工具名、非法参数、缺少要求的 `purpose` | `validate_call()` 给出 `UNKNOWN_TOOL`、`INVALID_TOOL_ARGUMENTS`、`INVALID_TOOL_PURPOSE` 等错误和 `issues` | 是 |
| 钩子准备抛出异常 | 受影响项返回 `BATCH_PREPARATION_FAILED`，状态为 `not_started` | 否 |
| 派发开始时已取消，或准入时发现注册、绑定或函数已失效 | `TASK_CANCELLED` 或 `TOOL_REVOKED` | 否 |
| 沙箱拒绝操作或审批未通过 | 后端返回 `PERMISSION_DENIED` 或 `APPROVAL_REJECTED` 等结果 | 否 |
| 业务函数抛出超时或一般异常 | `TOOL_TIMEOUT` 或 `TOOL_EXECUTION_ERROR`，`outcome` 为 `unknown`。日志写入异常单独抛出 | 否 |

## 快照与调用资格

[`ToolScope.snapshot()`](../../src/agent_org/harness/capabilities/tools/scope.py)固定作用域、回合、步骤、注册身份、工具定义、钩子、绑定和说明数据。适配器检查宿主名册中的运行时对象、作用域及适配器身份。Worker ID 相同也不能取代对象归属，核对失败报 `WORKER_SCOPE_MISMATCH`。模型回合内发布快照会切换 `step_id`，`state.validate_catalog()` 只试算目录，不替换模型步骤。

[`ToolSnapshot`](../../src/agent_org/harness/capabilities/tools/snapshot.py) 检查保留字段冲突和 `ToolSpec.requires_tools`。本步缺少依赖时抛出 `TOOL_DEPENDENCY_MISSING`。`model_tools()` 交付发布定义的深拷贝，`schemas()` 返回从同一份参数生成的[校验视图](../../src/agent_org/harness/capabilities/tools/schema.py)，包括扩展元数据和操作分支的条件约束。支持 `bind_snapshot` 的模型接收冻结定义，否则循环调用 `bind_tools(snapshot.functions)`。每步按本步字段渲染示例并替换系统消息中的动态说明。

准备和执行前按工具名核对原注册身份、函数和依赖。撤销后重新登记相同函数、停用再启用或更换批次钩子都会使受影响工具的旧调用失效。依赖失效会传给依赖它的工具，独立项仍可执行。新增项只在新快照中可见。回合内同一步骤只能准备一次非空批次，回合外的直接调用不按步骤 ID 去重。

## 参数校验与纠错

[`validate_call()`](../../src/agent_org/harness/capabilities/tools/validation.py) 对工具名为字符串的每个调用执行一次。参数须为字典，原始字符串会收到 JSON 语法位置或对象格式提示。校验器拒绝顶层 `auth`、`worker_id`、`conversation_id`、`run_id`、`batch_id` 和 `snapshot`。工具未声明 `arguments` 时，多套一层同名对象会得到 `TOOL_ARGUMENT_NESTING`。随后检查用途字段、工具名和本步 Schema，覆盖必填项、枚举、范围、额外字段和操作分支。整数不接受布尔值或 `1.0`，Schema 问题去重后最多返回 12 项。

调用方传入 `invalid_ids` 时，[适配器](../../src/agent_org/harness/capabilities/tools/adapter.py)在 `dispatch()` 返回前向集合追加实际因参数格式被拒绝的调用 ID。预校验失败但派发时已取消的调用只返回 `TASK_CANCELLED`，不附加 `error.recovery`，也不计入纠错。同批中已经返回的格式错误仍然计数。

[FormatRecovery.observe](../../src/agent_org/harness/capabilities/tools/validation.py) 在一次运行内按工具名统计格式拒绝轮次。同一工具在一批中有多项错误也只加一次，同批成功项不会抵消错误。未出现该工具的批次保留计数，再次出现且没有格式拒绝时清零。模型循环在格式拒绝回执的 `error.recovery` 中写入轮数、上限和下一步动作。达到上限后，循环写入整批回执并发出结果事件，再抛出 `ToolFormatRecoveryExhausted`。

## 批次准备与派发

1. [适配器](../../src/agent_org/harness/capabilities/tools/adapter.py)复核取消、注册身份、回合、步骤和钩子，依注册顺序进入[匹配的处理器](tool-usage.md#宿主批次前置处理器)。每个注册项每批最多准备一次。准备失败只阻止依赖该处理器的调用，其他合法调用仍可执行。`dispatch()` 只能在该上下文内使用一次，过期或重复使用会抛出 `TOOL_BATCH_ALREADY_SETTLED`。
2. [派发器](../../src/agent_org/harness/capabilities/tools/dispatcher.py)检查名称、参数对象和取消状态。对通过准备的调用，在作用域锁内复核注册身份、回合、步骤、原绑定和函数身份，按工具名登记在途调用，锁外执行业务，结束时解除登记。默认只并发执行连续的 `parallel_safe` 工具，分段调度时控制调用可使用独立线程池。`parallel=False` 串行，`True` 放宽并发限制但保留调度屏障。[沙箱回合名额](background-jobs.md#执行名额与等待)单独计算。
3. [扩展](../../src/agent_org/harness/capabilities/tools/extensions.py)按注册顺序执行。输入扩展复查字段的适用性、必填性和值，再从业务参数中取出该字段。拒绝回调须保留原 ID 和失败状态。未装用途扩展的直接调用若传入非字典参数，派发器保留兼容反馈“工具格式错误”。
4. 派发器按需重组操作参数，调用 `runtime_invoke` 或直接执行函数，深拷贝结果并按可信定义标记执行能力。逐项资源和批次资源各自逆序退出。清理异常会保留已有结果，关闭受影响的作用域，在 [Worker 收尾时](host.md#关闭失败与重试)报告。
5. [模型循环](../../src/agent_org/harness/agent_loop/loop.py)分离 `file_changes` 交给事件，按原 ID 保存回执，再向观察者交付副本。[诊断日志](../../src/agent_org/harness/log/recorder.py)与会话历史分开，诊断参数遮蔽 `write_stdin` 的输入正文及其他工具的 `auth` 字段。缺失回执按[会话恢复规则](worker.md#补齐缺失的工具回执)处理。

## 宿主直接调用

将项目的 `src` 加入 `PYTHONPATH` 后可运行以下示例。它使用临时 Worker 和普通函数，不启动模型或沙箱。

```python
from agent_org.harness.context.messages import ToolCall
from agent_org.host import Host


def lookup(label: str) -> str:
    """回显报价口径。例如 lookup('含税') 返回含税。"""
    return label


with Host(sandbox_directory=None) as host:
    adapter = host.tools
    state = host.open_worker('quote-1')
    scope = state.scope
    remove = state.register_tools([lookup])
    snapshot = adapter.snapshot(scope=scope, selection=['lookup'])
    call = ToolCall('q1', 'lookup', {'label': '含税'})
    (result,) = adapter.execute_tool_calls([call], scope=scope, snapshot=snapshot)
    assert result.content == '含税'
    remove()
    host.close_worker(state)
```

- `snapshot()`、`before_tool_batch()` 和 `execute_tool_calls()` 接受 `state=state` 或 `scope=state.scope`，必须且只能提供其中一个。`WorkerToolState` 是 `WorkerRuntime` 的类型别名。
- `execute_tool_calls()` 省略 `snapshot` 时会取得新快照，再经过同一批次入口。处理已经发给模型的步骤时传入原快照。直接调用方取得按输入顺序排列的 `ToolMessage` 列表。
- 示例中的新 Worker 未安装[用途扩展](tool-usage.md#worker-的本地工具)。进入 `AgentLoop` 后，普通工具需要非空 `purpose`，如 `{"label":"含税","purpose":"核对报价口径"}`。
- 直接调用不会自动写入会话历史，也不经过模型循环的纠错计数。`host.close_worker(state)` 释放单个 Worker，离开 `with Host(...)` 回收整个宿主。

回归范围见[宿主与工具测试](../../tests/README.md#宿主与工具)。
