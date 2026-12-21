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

## 架构设计记录

从[设计记录入口](../.agents/notes/AGENTS.md)按议题查阅[架构提案](../.agents/notes/proposed/architecture/)、[已实施的决定](../.agents/notes/implemented/architecture/)和[否决理由](../.agents/notes/rejected/)。[归档](../.agents/notes/archived/architecture/)只用于追溯。接口与使用限制以[现行架构](architecture.md)及对应子系统为准。

## 本地需求与设计

本机的 `需求与验收_基础用户需求.md` 位于本目录。查本机架构提案时单独检索 `.agents/notes/local/proposed/architecture/`。两处资料均受 [Git 忽略规则](../.gitignore)保护，克隆仓库不会取得副本。
