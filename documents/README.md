# Agent-org 文档导航

[总体架构](architecture.md)说明组件关系、主要运行流程和扩展入口。[开发与验收](development.md)提供启动方式、配置和验证要求，[隔离测试](../tests/README.md)列出环境与覆盖范围。

## 子系统参考

| 任务 | 入口 |
| --- | --- |
| 创建和回收 Worker，恢复会话 | [宿主生命周期](subsystems/host.md) · [Worker 运行与恢复](subsystems/worker.md) |
| 注册工具，核对快照、校验与派发 | [工具使用说明](subsystems/tool-usage.md) · [工具适配器与调用流程](subsystems/tool-adapter.md) |
| 组织 Skill 和插件，接入远端工具 | [Skill 与插件目录](subsystems/skills-and-plugins.md) · [MCP 客户端](subsystems/mcp-client.md) |
| 绑定工作区，审批操作，管理作业和回执 | [Windows 沙箱](subsystems/windows-sandbox.md) · [Harness 后台作业与交互](subsystems/background-jobs.md) |

## 项目规范

[编码规范](core-guidelines/README.md) · [防御性模式](defensive-patterns/) · [故障复盘](postmortem/) · [文档管理规范](documentation-guidelines.md)

查决策依据时先看[设计记录入口](../.agents/notes/AGENTS.md)。

## 待实现架构

| 实施文档 | 当前代码与目标的差距 |
| --- | --- |
| [工具参数校验与纠错](待实现架构_工具参数校验与纠错.md) | 当前由 [ToolAdapter](../src/agent_org/harness/capabilities/tools/adapter.py) 发起参数校验。目标是各工具维护校验规则和纠错提示，适配器负责发布与路由 |
| [Worker 权限与插件启动](待实现架构_Worker权限与插件启动.md) | 当前使用插件开关和工具作用域。按 ID 默认拒绝的三张授权表、独立 `plugin` 工具和新版插件 Python 工具按需装配尚未实现 |

## 历史架构

| 归档 | 阅读用途 |
| --- | --- |
| [v1.5 专属工具适配器与沙箱](历史架构_v1.5_专属工具适配器与沙箱.md) | 追溯单 Worker 适配器、会话凭证和沙箱权限边界 |
| [v1.6.1 共享适配器与批次前置钩子](历史架构_v1.6.1_共享适配器与批次前置钩子.md) | 对照共享作用域和批次准备的原始方案与后续实现 |

## 本地需求与设计

以下四份文件按[忽略规则](../.gitignore)仅保存在本机，克隆仓库不会取得副本。

| 本地文件 | 内容 |
| --- | --- |
| `需求与验收_基础用户需求.md` | 32 项产品需求及报价、纪要等场景的验收条件 |
| `待实现架构_多任务协作与项目管理.md` | Router 派工、项目级决定、交付版本与跨进程执行 |
| `待实现架构_长期记忆与实验方案.md` | 跨会话证据、记忆检索与离线评测方案 |
| `待实现架构_Router上下文与个性化反馈.md` | 意图识别、偏好记录和反馈实验 |
