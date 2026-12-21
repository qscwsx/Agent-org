# Agent Note: 沙箱凭证与后端独立鉴权

Status: implemented

## 问题

工具适配器同时管理会话、推断资源权限和准备文件写入时，增加后端就需要修改共享调用逻辑。并发请求还可能因切换全局会话而用错身份。`a981529` 收录的原稿注明讨论日期为 2026-12-07，`14c60eb` 交付 v1.5 的凭证透传和回执恢复。

## 设计决定

- 宿主管理绑定。可信调用链把本机凭证交给指定的沙箱工具，后端核对会话、资源边界和具体操作。`purpose` 只能解释意图，`call.id` 用于关联回执。两者都不能授予权限。接口见[绑定与调用标识](../../../../documents/subsystems/windows-sandbox.md#绑定与调用标识)。
- 注册、发布、准入和操作授权分别判断。即使工具可见，后端也可拒绝操作。审批按具体动作授权，同一作业的读取和取消不得共用批准。[权限与审批](../../../../documents/subsystems/windows-sandbox.md#权限与审批)定义请求内容、迟到结果和重复调用的处理。
- 第三方服务用自己的授权。远端动作已发出但结果未明时，保留未知状态，恢复后按原调用核实。[MCP 故障处理](../../../../documents/subsystems/mcp-client.md#故障处理与恢复)说明如何补齐缺失回执。

## 备选方案与取舍

先提交会话再提交操作会让并发请求依赖额外的配对状态。切换全局当前会话容易使调用串用身份。让每个业务函数解析凭证又会分散校验。显式传递内部凭证、在后端统一核验，使本机工具和远端服务可以使用各自的身份体系。当时也暂缓建设全局权限中心、统一后端凭证和独立 RPC 服务。

只读环境保留写工具可以让后端说明拒绝原因，代价是占用上下文并可能产生额外调用。应分别观察正确的权限拒绝、重复尝试与时延。固定回放不能说明实际模型选工具的效果。

## 影响

[工具适配器的职责与凭证传递](../../proposed/architecture/2026-12-16-tool-adapter-boundary.md)沿用后端独立鉴权，拟调整调用方传入凭证的方式。以下描述已交付的调用链。

v1.5 将凭证固定在专属适配器的包装器中。[进程内共享适配器](2026-12-11-shared-tool-adapter.md)把注入时点移到逐次调用，延续后端独立鉴权和原绑定核验。旧凭证、旧快照及迟到审批不能借用新权限。重绑前须确认旧边界已收回，详见[暂停、重绑与恢复](../../../../documents/subsystems/windows-sandbox.md#暂停重绑与恢复)。

沙箱凭证不经模型或 MCP 参数传递。PowerShell 作业会[继承宿主环境](../../../../documents/subsystems/windows-sandbox.md#命令与作业)，其他服务的秘密仍可能随环境进入子进程。停用文件写工具也无法代替对脚本的 Windows 权限限制。

## 验证

[沙箱管理测试](../../../../tests/test_sandbox_manager.py)核对缺失和失效凭证、一次性审批、动作区别、换代与清理重试。[文件与进程回归](../../../../tests/README.md#windows-沙箱)覆盖竞争写入、目录变化、权限和环境继承。[MCP 断联测试](../../../../tests/test_mcp_client.py)用模拟服务核对结果未知时只写入一次、重连后可查询原回执。`test_restored_worker_queries_original_receipt` 在结果写入历史后的通知阶段触发中断，未覆盖远端已执行而本地结果落盘前崩溃的窗口。用例也未验证审批界面。

### v1.5 固定报价回放

`14c60eb` 记录了以 `3ac016f` 为基线的迁移对照。迁移前后使用相同的可写绑定和模拟模型，各运行三次。四个报价动作中三个首次参数合法。首次启动故意漏掉 `timeout_ms`，修正一次后完成，重复启动和权限拒绝均为零。每次六个请求的 UTF-8 消息合计 8,147 字节，含工具定义的 HTTP 正文合计 47,519 字节。迁移前后耗时中位数分别为 0.495 秒和 0.516 秒。[当前固定回放](../../../../tests/test_sandbox_harness.py)断言动作数、首次合法数、纠错数、重复启动数、任务完成和请求数。历史耗时和字节数只用于追溯，真实模型的选工具效果需另行评估。

### 讨论依据

v1.5 曾讨论暂缓独立服务，还提出取消工具补充说明自动注入。后者不属于已交付决定，[工具说明](../../../../documents/subsystems/tool-usage.md#模型如何收到工具说明)仍支持 `ToolSpec.instructions`。

原始方案见提交 `a981529`、`d2de81b` 和 `3ac016f`。v1.5 的 D01–D09、接口对照及历史验收清单保存在 `a42cc80` 的历史稿中。以下资料仅作当时讨论的背景。

- [OWASP 授权指南](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html) 和 [OWASP 会话管理指南](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)
- [Python multiprocessing](https://docs.python.org/3/library/multiprocessing.html) 和 [Python contextvars](https://docs.python.org/3/library/contextvars.html)
- [Inside the Codex sandbox](https://openai.com/index/inside-the-codex-sandbox/) 和 [Codex 权限说明](https://learn.chatgpt.com/docs/agent-approvals-security)
