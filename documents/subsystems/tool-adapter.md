# 工具适配器与调用流程

[ToolAdapter](../../src/agent_org/harness/capabilities/tools/adapter.py)接收工具定义，提供工具列表与 Schema，按名称把调用和单项凭证交给目标函数，按原调用号返回结果。[WorkerTools](../../src/agent_org/harness/worker_tools.py) 是宿主共享的 `host.tools`，负责核对 Worker、组织准备和结算。独立适配器与注册表共用[定义准备函数](../../src/agent_org/harness/capabilities/tools/contracts.py)。适配器不创建或持有注册表。宿主接入见[工具使用说明](tool-usage.md)。

## 独立调用

将项目的 `src` 加入 `PYTHONPATH`。以下代码只需要一个普通函数。

```python
from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.context.messages import ToolCall


def echo(value: str) -> str:
    """返回输入文本。例如 echo('甲') 返回甲。"""
    return value


tools = ToolAdapter([echo])
snapshot = tools.snapshot()
assert set(snapshot.schemas()) == {'echo'}
call = ToolCall('1', 'echo', {'value': '甲'})
result, = tools.execute_tool_calls([call], snapshot=snapshot)
assert (result.tool_call_id, result.content) == ('1', '甲')
```

独立目录在构造时确定。用 `snapshot(selection=['echo'])` 限定本次发布范围。独立调用按输入顺序执行，省略 `snapshot` 时使用完整目录。它与宿主入口共用工具校验和路由，不创建 Worker、模型循环或沙箱。

### 直接接入沙箱

调用方先通过 [SandboxManager.open_session](windows-sandbox.md#建立绑定) 取得活动会话 `session`，并在会话工作区内准备可读的 `报价.txt`。以下接入片段在独立目录中发布八个沙箱工具，本次只选择 `read_file`。

```python
from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.capabilities.tools.builtin import sandbox_definitions
from agent_org.harness.context.messages import ToolCall
from agent_org.harness.sandbox_tools import sandbox_binding

tools = ToolAdapter(sandbox_definitions())
snapshot = tools.snapshot(['read_file'])
call = ToolCall('read-1', 'read_file', {'path': '报价.txt'})
with sandbox_binding(session, snapshot.specs) as binding:
    result, = tools.execute_tool_calls(
        [call], snapshot=snapshot, binding=binding, auth=session.session_id,
    )
assert result.tool_call_id == 'read-1'
assert result.content['success']
```

[独立绑定](../../src/agent_org/harness/sandbox_tools.py)使用给定会话处理原调用号、作业短编号和批内文件版本。传入的定义决定哪些工具接入该会话。上下文退出时释放回调和订阅，会话仍由创建者关闭。同一会话同时只能有一个接入方，已经由 Worker 接管时请使用[宿主入口](#宿主直接调用)。退出后再使用旧入口，依赖它的调用会收到 `BATCH_PREPARATION_FAILED`。

`binding` 指定目标，[`auth`](#传递调用凭证) 提供每次调用的凭证。只传其中一个不能获得沙箱权限。多次调用可复用同一个绑定，凭证须随每批分别传入。

## 一次工具调用如何完成

| 阶段 | 负责的代码 | 行为 |
| --- | --- | --- |
| 发布本步工具 | [AgentLoop.run](../../src/agent_org/harness/agent_loop/loop.py) → [WorkerTools.snapshot](../../src/agent_org/harness/worker_tools.py) → [ToolScope.snapshot](../../src/agent_org/harness/tool_scope.py) | 固定本步的注册身份、工具定义、说明数据及两套 Schema。环境说明由上层另行获取。 |
| 接收模型调用 | [AgentLoop.run](../../src/agent_org/harness/agent_loop/loop.py) · [ModelAdapter._parse_tool_arguments](../../src/agent_org/harness/model/base.py) | 按调用序号拼接模型输出。ID 和名称须非空，同批 ID 须唯一，标识错误会抛出 `ValueError`。解析失败或参数不是 JSON 对象时保留原参数字符串，模型提供规范化方法时再调用它。 |
| 校验与准备 | [WorkerTools.before_tool_batch](../../src/agent_org/harness/worker_tools.py) | 核对作用域与快照归属，复制调用，复查对象和 ID。按原快照校验。普通批次钩子按定义 ID 选择有效项。Worker 识别本代沙箱标记并向后端交付匹配项的凭证和本步函数，沙箱据此区分截图读取、内置写入和自定义操作。 |
| 逐项执行 | [dispatch_batch](../../src/agent_org/harness/worker_dispatch.py) · [InputExtension.extract](../../src/agent_org/harness/capabilities/tools/extensions.py) | 作用域复核撤权、取消和步骤，登记在途调用。扩展提取字段，由适配器转交目标函数。沙箱和 MCP 在各自入口复核操作资格。 |
| 返回结果 | [dispatch_batch](../../src/agent_org/harness/worker_dispatch.py) → [AgentLoop.run](../../src/agent_org/harness/agent_loop/loop.py) | 按输入顺序返回带原调用 ID 的 `ToolMessage`。循环按 `invalid_ids` 统计纠错，经生命周期回调处理后，先写整批回执，再发出 `tool_end` 事件。 |

同批中一个调用缺参，其他合法调用仍可执行。批次本身的身份错误会中止整批，例如空白或重复的调用 ID 会引发 `ValueError`，跨 Worker 使用快照会报 `TOOL_SNAPSHOT_OWNER_MISMATCH`。

| 情况 | 返回或抛出的结果 | 计入格式纠错 |
| --- | --- | --- |
| 未发布的工具名、非法参数、缺少要求的 `purpose` | `validate_call()` 给出 `UNKNOWN_TOOL`、`INVALID_TOOL_ARGUMENTS`、`INVALID_TOOL_PURPOSE` 等错误和 `issues` | 是 |
| 钩子准备抛出异常 | 受影响项返回 `BATCH_PREPARATION_FAILED`，状态为 `not_started` | 否 |
| 派发开始时已取消，或准入时发现注册、绑定或函数已失效 | `TASK_CANCELLED` 或 `TOOL_REVOKED` | 否 |
| 沙箱拒绝操作或审批未通过 | 后端返回 `PERMISSION_DENIED` 或 `APPROVAL_REJECTED` 等结果 | 否 |
| 业务函数抛出超时或一般异常 | `TOOL_TIMEOUT` 或 `TOOL_EXECUTION_ERROR`，`outcome` 为 `unknown`。日志写入异常单独抛出 | 否 |
| 最终业务结果无法编码为 JSON | [结算入口](../../src/agent_org/harness/capabilities/tools/batch.py)在写入投递台账和历史前返回 `INVALID_TOOL_RESULT`，保留调用号，`outcome` 为 `unknown`。同批其他项和后续回合可继续 | 否 |

## 快照与调用资格

[`ToolScope.snapshot()`](../../src/agent_org/harness/tool_scope.py)生成 `WorkerSnapshot`，在通用快照上附加回合、步骤、注册身份和 Skill 目录。快照不保存沙箱凭证。宿主入口按名册检查运行时、作用域和入口对象身份。Worker ID 相同也不能取代对象归属，核对失败报 `WORKER_SCOPE_MISMATCH`。模型回合内发布快照会切换 `step_id`，`state.validate_catalog()` 只试算目录，不替换模型步骤。

[`ToolSnapshot`](../../src/agent_org/harness/capabilities/tools/snapshot.py) 检查保留字段冲突和 `ToolSpec.requires_tools`。本步缺少依赖时抛出 `TOOL_DEPENDENCY_MISSING`。`model_tools()` 交付发布定义的深拷贝，`schemas()` 返回从同一份参数生成的[校验视图](../../src/agent_org/harness/capabilities/tools/schema.py)，包括扩展元数据和操作分支的条件约束。支持 `bind_snapshot` 的模型接收冻结定义，否则循环调用 `bind_tools(snapshot.functions)`。每步按本步字段渲染示例并替换系统消息中的动态说明。

准备和执行前按工具名复核可见范围、公共或私有登记身份、局部权限版本和依赖。普通函数同时复核函数身份。每步临时构造的包装按原登记与包装版本复核。包装规则和局部版本留在私有视图，公共定义撤销后所有视图立即失去对应条目。撤销后重新登记相同函数、停用再启用或更换批次钩子都会使受影响工具的旧调用失效。依赖失效会传给依赖它的工具，独立项仍可执行。新增项只在新快照中可见。回合内同一步骤只能准备一次非空批次，回合外的直接调用不按步骤 ID 去重。

## 参数校验与纠错

[`validate_call()`](../../src/agent_org/harness/capabilities/tools/validation.py) 由对应的 [ToolSpec.validate](../../src/agent_org/harness/capabilities/tools/contracts.py) 调用，未发布的名称由快照直接交给公共校验器。参数须为字典，原始字符串会收到 JSON 语法位置或对象格式提示。校验器拒绝顶层 `auth`、`worker_id`、`conversation_id`、`run_id`、`batch_id` 和 `snapshot`。工具未声明 `arguments` 时，多套一层同名对象会得到 `TOOL_ARGUMENT_NESTING`。随后检查用途字段、工具名和本步 Schema，覆盖必填项、枚举、范围、额外字段和操作分支。整数不接受布尔值或 `1.0`，Schema 问题去重后最多返回 12 项。

调用方传入 `invalid_ids` 时，[宿主入口](../../src/agent_org/harness/worker_tools.py)在 `dispatch()` 返回前向集合追加实际因参数格式被拒绝的调用 ID。预校验失败但派发时已取消的调用只返回 `TASK_CANCELLED`，不附加 `error.recovery`，也不计入纠错。同批中已经返回的格式错误仍然计数。

[FormatRecovery.observe](../../src/agent_org/harness/capabilities/tools/validation.py) 在一次运行内按工具名统计格式拒绝轮次。同一工具在一批中有多项错误也只加一次，同批成功项不会抵消错误。未出现该工具的批次保留计数，再次出现且没有格式拒绝时清零。模型循环在格式拒绝回执的 `error.recovery` 中写入轮数、上限和下一步动作。达到上限后，循环写入整批回执并发出结果事件，再抛出 `ToolFormatRecoveryExhausted`。

## 批次准备与派发

1. [宿主入口](../../src/agent_org/harness/worker_tools.py)复核取消、注册身份、回合、步骤和钩子，依注册顺序进入[匹配的处理器](tool-usage.md#宿主批次前置处理器)。每个注册项每批最多准备一次。准备失败只阻止依赖该处理器的调用，其他合法调用仍可执行。`dispatch()` 只能在该上下文内使用一次，过期或重复使用会抛出 `TOOL_BATCH_ALREADY_SETTLED`。
2. [派发器](../../src/agent_org/harness/worker_dispatch.py)安排并发顺序。每项执行前由作用域在锁内复核注册身份、回合、步骤及函数，登记在途调用。锁外执行业务，结束时解除登记。默认只并发执行连续的 `parallel_safe` 工具，分段调度时控制调用可使用独立线程池。`parallel=False` 串行，`True` 放宽并发限制但保留调度屏障。[沙箱回合名额](background-jobs.md#执行名额与等待)单独计算。
3. [Worker 派发器](../../src/agent_org/harness/worker_dispatch.py)按注册顺序执行扩展，保留逐项准入与后续执行的闭包。[输入扩展](../../src/agent_org/harness/capabilities/tools/extensions.py)只从业务参数中取出已校验的字段并返回本次数据。拒绝回调须保留原 ID 和失败状态。未装用途扩展的直接调用若传入非字典参数，宿主入口保留兼容反馈“工具格式错误”。
4. [工具执行入口](../../src/agent_org/harness/capabilities/tools/contracts.py)按声明重组操作参数，调用 `runtime_invoke` 或直接执行函数。适配器复制返回值并按可信定义标记执行能力。`ToolAdapter.route` 不接收上层的执行闭包。普通函数直接返回结果，沙箱操作使用逐调用的受限入口。遇到 `SkillRequest` 或 `RemoteRequest` 时，[Worker](../../src/agent_org/harness/runtime.py)按原工具声明和当前资格处理，在扩展收尾前替换为真实回执。逐项资源和批次资源各自逆序退出。清理异常会保留已有结果，关闭受影响的作用域，在 [Worker 收尾时](host.md#关闭失败与重试)报告。
5. [模型循环](../../src/agent_org/harness/agent_loop/loop.py)分离 `file_changes` 交给事件，按原 ID 保存回执，再向观察者交付副本。[诊断参数](../../src/agent_org/harness/log/tool_arguments.py)遮蔽内置 `write_stdin` 的输入正文及业务参数中的 `auth` 字段。自定义沙箱工具可能用任意字段传入进程输入，诊断副本隐藏整份参数。原生会话历史保留业务调用。缺失回执按[会话恢复规则](worker.md#补齐缺失的工具回执)处理。

## 传递调用凭证

两个入口均接受与 `ToolCall.arguments` 分开的关键字参数 `auth`。单项可以传字符串，多项传以调用 ID 为键的映射，例如 `auth={'q1': sid, 'q2': sid}`。凭证按调用号复制，空缺项收到 `None`。多项传单个字符串会触发 `ValueError`，避免把一种身份广播给整批工具。普通工具和常规批次钩子不会收到凭证。可信自定义工具可以用 [credential_tool](../../src/agent_org/harness/capabilities/tools/contracts.py) 声明内部关键字参数 `auth`，由自己的后端核验。

[沙箱调用](windows-sandbox.md#绑定与调用标识)需要上层在每次调用时提供本代凭证。宿主直接调用可用 `host.tools.execute_tool_calls([call], state=state, auth=sid)`。模型回合由可信上层按发布定义选取目标并传入凭证，模型只能提供业务参数。批次写入准备和实际执行使用相同的单项凭证。后端拒绝沿用原错误内容，只在调用抛出异常时由适配器统一处理。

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

- `snapshot()`、`before_tool_batch()` 和 `execute_tool_calls()` 接受 `state=state` 或 `scope=state.scope`，必须且只能提供其中一个。宿主入口的类型为 `WorkerTools`，状态类型从 [runtime.py](../../src/agent_org/harness/runtime.py) 导入 `WorkerRuntime`。
- `execute_tool_calls()` 省略 `snapshot` 时会取得新快照，再经过同一批次入口。处理已经发给模型的步骤时传入原快照。直接调用方取得按输入顺序排列的 `ToolMessage` 列表。
- 示例中的新 Worker 未安装[用途扩展](tool-usage.md#worker-的本地工具)。进入 `AgentLoop` 后，普通工具需要非空 `purpose`，如 `{"label":"含税","purpose":"核对报价口径"}`。
- 直接调用不会自动写入会话历史，也不经过模型循环的纠错计数。`host.close_worker(state)` 释放单个 Worker，离开 `with Host(...)` 回收整个宿主。

回归范围见[宿主与工具测试](../../tests/README.md#宿主与工具)。
