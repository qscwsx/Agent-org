# Agent Note: 沙箱工具直接使用沙箱接口

Status: proposed

## 问题

[独立适配器](../../../../documents/subsystems/tool-adapter.md#独立调用)可以调用普通函数。把宿主已包装的沙箱工具交给同一个适配器时，即使传入凭证，[sandbox_arguments](../../../../src/agent_org/harness/sandbox_tools.py) 仍会先读取 `state.sandbox_tools`。独立调用没有 `WorkerRuntime`，请求在到达沙箱前就失败。

## 影响范围

核对 `5631e73` 的[内置清单](../../../../src/agent_org/harness/capabilities/tools/builtin/manifest.json)及[装配入口](../../../../src/agent_org/harness/capabilities/tools/builtin/__init__.py)，以下八个工具都经过 `bind_sandbox_tool`。它们的业务函数已经接受 `invoke` 和 `auth`，需要调整的是包装器取得调用入口的方式。

| 类别 | 工具 | 迁移时保留的行为 |
| --- | --- | --- |
| 文件 | [read_file](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py)、[write_file](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/write_file.py) | 分页读取、观测确认和同批写入条件 |
| 命令 | [powershell](../../../../src/agent_org/harness/capabilities/tools/builtin/shell/powershell.py) | 原调用号、审批和作业回执 |
| 作业 | [read_job_output](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/read_job_output.py)、[write_stdin](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/write_stdin.py)、[wait_job](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/wait_job.py)、[cancel_job](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/cancel_job.py)、[list_jobs](../../../../src/agent_org/harness/capabilities/tools/builtin/jobs/list_jobs.py) | 作业归属、交互编号、续读游标、等待和取消 |

[view_image](../../../../src/agent_org/harness/capabilities/tools/builtin/common/view_image.py) 通过另一条路径读取 `state.sandbox_tools`。它还使用截图目录和模型图片输入开关。沙箱读图入口应单独提供，保留这两项运行条件和投递时的权限复核。[skill](../../../../src/agent_org/harness/capabilities/tools/builtin/common/skill.py) 使用会话的技能目录，未借 Worker 获取沙箱入口，不在本议题内。

## 已确定的处理方向

沙箱工具直接依赖沙箱提供的调用接口。可信调用方提供目标入口、调用号和本次凭证，工具无需通过 `WorkerRuntime` 查找沙箱。沿用[工具适配器的职责与凭证传递](../../implemented/architecture/2026-12-16-tool-adapter-boundary.md)，通用适配器保持独立，业务参数与凭证分开。凭证缺失也交给沙箱裁定，不能用传入的凭证切换目标会话或借用默认身份。

以 `read_file` 为例，工具继续通过 [Invoke](../../../../src/agent_org/harness/capabilities/tools/builtin/arguments.py) 转交读取参数。接入时须保留 [SandboxSession.execute](../../../../src/agent_org/sandbox/session.py) 对原调用号和凭证的处理。直接使用会自行补入会话凭证的 `SandboxSession.invoke` 会改变缺凭证时的行为。

## 验收条件

1. 使用正式装配的八个工具和模拟沙箱接口，不创建 Worker 或 AgentLoop。逐项核对业务参数、调用号、凭证和回执。有效、缺失、失效、跨会话凭证均由指定沙箱处理。
2. 同一批次有两项写入时，准备和执行各自使用原凭证。重绑后旧调用不能获得新权限，普通工具不受影响。
3. 在宿主调用中回归[作业短编号与送达](../../../../documents/subsystems/background-jobs.md#工具快照与短编号)及[截图读取与投递](../../../../documents/subsystems/tool-usage.md#view_image)。保留未挂载时的本地截图行为，已挂载时不能绕过沙箱读取。
