# Agent Note: 沙箱工具直接使用沙箱接口

Status: implemented

## 问题

在 `5631e73` 中，独立适配器能够调用普通函数，但八个内置沙箱工具的包装器通过 `state.sandbox_tools` 取得目标入口。没有 Worker 时，即使提供了正确凭证，请求也会在进入沙箱前失败。

## 设计决定

[宿主和独立调用方](../../../../documents/subsystems/tool-adapter.md#直接接入沙箱)共用[内置清单](../../../../src/agent_org/harness/capabilities/tools/builtin/manifest.json)和[装配入口](../../../../src/agent_org/harness/capabilities/tools/builtin/__init__.py)。以下八个工具通过 [bind_sandbox_tool](../../../../src/agent_org/harness/capabilities/tools/builtin/sandbox.py) 接受本次专用的 `invoke` 和显式提供的 `auth`。

| 类别 | 工具 | 迁移时保留的行为 |
| --- | --- | --- |
| 文件 | [read_file](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py)、[write_file](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/write_file.py) | 分页读取、观测确认和同批写入条件 |
| 命令 | [powershell](../../../../src/agent_org/harness/capabilities/tools/builtin/shell/powershell.py) | 原调用号、审批和作业回执 |
| 作业 | [read_job_output](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/read_job_output.py)、[write_stdin](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/write_stdin.py)、[wait_job](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/wait_job.py)、[cancel_job](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/cancel_job.py)、[list_jobs](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/list_jobs.py) | 作业归属、交互编号、续读游标、等待和取消 |

[view_image](../../../../src/agent_org/harness/capabilities/tools/builtin/common/view_image.py) 通过 `ScreenshotSource` 取得运行目录、模型图片输入开关及可选的读取入口。有绑定时使用受控读取，投递时仍要复核。[skill](../../../../src/agent_org/harness/capabilities/tools/builtin/common/skill.py) 继续依赖会话技能目录。

## 备选方案与取舍

沙箱工具直接依赖沙箱提供的调用接口。可信调用方提供目标入口、调用号和本次凭证，工具无需通过 `WorkerRuntime` 查找沙箱。沿用[工具适配器的职责与凭证传递](2026-12-16-tool-adapter-boundary.md)，通用适配器保持独立，业务参数与凭证分开。凭证缺失也交给沙箱裁定，不能用传入的凭证切换目标会话或借用默认身份。

以 `read_file` 为例，工具继续通过 [Invoke](../../../../src/agent_org/harness/capabilities/tools/builtin/arguments.py) 转交读取参数。[单项入口](../../../../src/agent_org/harness/sandbox_tools.py)保留 [SandboxSession.execute](../../../../src/agent_org/sandbox/session.py) 对原调用号和凭证的处理。直接使用会自行补入会话凭证的 `SandboxSession.invoke` 会改变缺凭证时的行为。

## 影响

独立调用方用 `sandbox_binding(session, specs)` 管理本代入口的生命周期。宿主继续通过 [WorkerRuntime.attach_sandbox](../../../../src/agent_org/harness/runtime.py) 核对归属并注册批次钩子。两条路径共用写入条件、作业短编号和回执转换。没有目标时由沙箱返回拒绝，凭证不能用于切换目标。

当前入口要求工具名与沙箱动作名相同。解除这项限制见[工具直接调用沙箱操作接口](../../proposed/architecture/2026-12-21-sandbox-operation-interfaces.md)。业务函数仍显式接收内部参数，隐藏这些参数见[沙箱工具只声明业务参数](../../proposed/architecture/2026-12-20-tool-business-signatures.md)。

## 验证

- [独立工具测试](../../../../tests/test_independent_sandbox_tools.py)覆盖八个工具的调用号、参数、凭证和回执，核对跨会话拒绝、同批写入、并发使用相同调用号、入口回收和读图失败不回退。
- [Windows 管理器测试](../../../../tests/test_sandbox_manager.py)的 `test_direct_tool_session` 在隔离工作区核对缺少凭证时文件未创建、授予正确凭证后写入和读取成功，以及原调用号仍可查询回执。独立示例在新进程中读取真实测试文件，未加载宿主、Worker 运行时或模型循环。
- 全部 130 项隔离测试通过。固定报价回放在迁移前后各运行三次，每次均完成任务，四个动作中三次首次参数合法，纠错一次，无重复启动，六次请求共 47,027 字节，其中上下文 7,655 字节。用时中位数分别为 0.473 和 0.461 秒。结果只反映固定回放。
