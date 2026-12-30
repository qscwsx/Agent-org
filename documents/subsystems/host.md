# 宿主启动与生命周期

项目从 [`python -m agent_org`](../../src/agent_org/__main__.py) 进入[Host](../../src/agent_org/host/application.py)。宿主创建各组件，按调用方指定的 ID 打开 Worker，并在退出时统一回收资源。工具适配器和能力管理器都不创建 Worker。

命令行参数和隔离启动示例见[开发与验收](../development.md#启动项目)。

## 启动顺序

1. Host 建立空的 Worker 名册和历史路径索引。Worker 调用 `bind_history(path)` 时才登记路径，同一宿主内每个 Worker 与其历史路径一一对应。
2. Host 创建共享的 [WorkerTools](../../src/agent_org/harness/worker_tools.py) 入口 `host.tools`，通过 `host.owns_scope` 核对作用域归属。每个 Host 创建一个[能力域](../../src/agent_org/harness/capabilities/domain.py)，由唯一的 [CapabilityManager](../../src/agent_org/harness/capabilities/manager.py) 协调技能索引、插件发现和工具登记。同域重复创建管理器或公共注册表会抛出 `DUPLICATE_CAPABILITY_COMPONENT`。
3. [SandboxManager](../../src/agent_org/sandbox/manager.py) 打开私有状态目录。Windows 后端可用时，管理器核实未完成的绑定，成功恢复的会话保持暂停。`Host(sandbox_directory=None)` 跳过管理器的创建。
4. [Router](../../src/agent_org/router/runtime.py) 启动。`start()` 和 `close()` 只切换 `running` 状态。若 Router 启动失败，Host 依次关闭 Router、已创建的沙箱管理器和共享能力。

宿主就绪后，`host.open_worker(worker_id)` 先预留非空且未被占用的 ID，再在本进程内创建[WorkerRuntime](../../src/agent_org/harness/runtime.py)。Worker 从公共目录派生自己的工具作用域，初始化私有状态，复用公共管理器。独立技能、插件和内置工具的授权参数见[目录插件与工具绑定](skills-and-plugins.md#目录插件与工具绑定)。宿主完成可选的沙箱挂载后才登记实例。初始化失败时撤销本次创建的资源并释放预留的 ID。同一 ID 重新打开后，旧实例和旧快照均不能用于新 Worker。

模型回合见[Worker 运行与恢复](worker.md)。需要 MCP 时，通过[`services = host.open_mcp(state)`](mcp-client.md) 为已登记的 Worker 创建客户端，再用 `services.configure(selection)` 配置单个服务。

## 使用与关闭

按[开发入口](../development.md#启动项目)准备 Python 环境后运行下例，核对共享工具入口和独立开关。

```python
from agent_org.host import Host

# 显式禁用本机沙箱，便于在内存中核对共享能力和独立状态。
with Host(sandbox_directory=None) as host:
    quote = host.open_worker("报价", plugins={"builtin.view_image": False})
    notes = host.open_worker("纪要")
    assert quote.engine is notes.engine is host.tools
    assert "view_image" not in host.tools.snapshot(state=quote).schemas()
    host.close_worker(quote)
    assert "view_image" in host.tools.snapshot(state=notes).schemas()
```

| 操作 | 结果 |
| --- | --- |
| `host.open_worker(worker_id, binding=binding)` | 通过宿主的沙箱管理器新建并挂载工作区绑定，要求 `binding.agent_id == worker_id` |
| `host.close_worker(state)` | 请求取消该 Worker 的回合和调用。等待回合及工具批次结束，释放私有资源，关闭本宿主管理的当前绑定 |
| `host.close()` 或离开 `with Host()` | 拒绝新 Worker 和新工具调用，停止 Router，通知已登记的 Worker 取消，等待正在初始化的 Worker 回滚。回收 Worker 后，调用沙箱的 `shutdown()` 保留可恢复绑定，最后释放共享能力 |

### 关闭失败与重试

[WorkerRuntime](../../src/agent_org/harness/runtime.py) 通过 `add_cleanup()` 登记资源清理和可选的中断回调。关闭时，`request_cancel()` 先关闭作用域、取消回合并中断支持取消的服务。等回合和批次都退出后，运行时按登记的逆序释放资源。宿主在回收成功后释放历史路径和 Worker 身份。

| 失败 | 宿主保留的状态与后续操作 |
| --- | --- |
| `WORKER_STARTUP_PENDING` | 宿主停止接收新工作，但仍有 Worker 正在初始化。等初始化退出后重试 `host.close()`。 |
| `WORKER_CLEANUP_PENDING` | Worker 等待回合或批次退出超时。公共资源仍保留，待在途操作退出后重试原关闭操作。 |
| `WORKER_CLEANUP_UNCONFIRMED` | 批次资源清理曾抛出异常。检查异常链和对应资源，已返回的工具结果不能证明资源已释放。 |
| `CLEANUP_PENDING` | `host.close_worker(state)` 关闭沙箱会话时尚未确认清理完成。宿主保留原会话 ID 和 Worker 身份，用原实例重试关闭。 |

宿主只负责关闭自己管理的沙箱绑定。外部管理器由持有方回收。重启接续时按[沙箱恢复流程](windows-sandbox.md#暂停重绑与恢复)核实并挂载原绑定。隔离验证见[宿主与工具测试](../../tests/README.md#宿主与工具)。
