# Agent Note: 专属工具适配器持有沙箱绑定

Status: implemented
Archived: 2026-12-20

## 问题

在单 Worker 调用链中，宿主需要让本机工具携带正确的会话凭证，并在 Worker 结束后释放绑定。

## 设计决定

`14c60eb`（2026-12-10）的 v1.5 实现中，每个 Worker 使用独立适配器。挂载时把会话凭证固定在工具包装器中，适配器负责绑定生命周期及沙箱批次准备。日期采用能核实这组实现的 v1.5 提交日期，之前的鉴权讨论另见[后端独立鉴权](../../implemented/architecture/2026-12-07-sandbox-authorization.md)。

## 备选方案与取舍

专属实例可以将工具和绑定放在一起管理。多个 Worker 重复装配公共定义时，实例数随 Worker 数量增长。直接把带有绑定的实例交给多个 Worker 使用，会混用授权、工具选择和取消状态。

## 影响

`c60d0fe` 引入[共享适配器和批次前置钩子](../../implemented/architecture/2026-12-11-shared-tool-adapter.md)，`142c38e` 移除独占路径。归档范围只包括专属实例、固定凭证和适配器直接管理沙箱的做法。后端独立鉴权继续生效。

## 验证

`14c60eb` 记录了隔离模型回放，`c60d0fe` 记录了三个模拟 Worker 的公共工具注册次数对照。`142c38e` 删除旧入口后，调用方须提供显式的 Worker 作用域。下表保留 `97f3b91` 时的接口对照，仅用于追溯。

| 已退出使用的做法 | `97f3b91` 的替代入口 |
| --- | --- |
| 每个 Worker 持有一个专属适配器 | `state = host.open_worker(worker_id)`，需要新沙箱时传 `binding=binding` |
| `adapter.attach_sandbox(...)`、`adapter.bind_sandbox(session)` | 挂载已有或恢复的会话用 `state.attach_sandbox(manager, auth=session.session_id)` |
| 在适配器注册插件、开关工具 | 使用 `state.register_plugin()`、`state.configure_plugins()` 和 `state.configure_tools()` |
| `adapter.register_tools()`、`adapter.replace_tool_set()` | `remove = state.register_tools([echo])` 返回撤销函数。`state.replace_tool_set(old, new)` 替换本 Worker 的一组定义 |
| 隐式使用当前 Worker | `host.tools.snapshot(state=state)` 和 `host.tools.execute_tool_calls(calls, state=state, snapshot=snapshot)`。也可改传 `scope=state.scope`，两种来源只能指定一个 |
| `adapter.close()` 或依靠旧绑定自动关闭会话 | 结束一个 Worker 调用 `host.close_worker(state)`，整个宿主退出调用 `host.close()` |
