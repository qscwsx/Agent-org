# Agent-org 工具

Worker 和 MCP 服务共用这个目录。常驻工具放在 `common/`，由 `common/plugin.json` 声明入口和函数名。按需加载的 Skill 各占一个子目录，由该目录的 `plugin.json` 声明 Skill 正文及可选工具入口。工具适配器从可信目录加载 Python 代码。

## 启动 MCP

在项目根目录的 PowerShell 中，使用同一个 Python 环境安装依赖并启动服务。

```powershell
$env:PYTHONNOUSERSITE = "1"
python -m pip install -r src/agent_org/harness/requirements.txt
$env:PYTHONPATH = (Resolve-Path src).Path
python -m agent_org.mcp
```

在 MCP 客户端中选择 stdio，命令填该环境的 Python 可执行文件，参数填 `-s -m agent_org.mcp`，环境变量 `PYTHONPATH` 填本项目 `src` 的绝对路径。`-s` 确保使用专用环境中的依赖。启动参数 `--tools-dir <路径>` 可指定其他可信插件目录。标准输出专供协议消息，启动和工具诊断写入标准错误。

## 列举和调用

`tools/list` 返回当前会话可调用的工具、说明和参数 Schema。`tools/call` 使用同一适配器校验并执行。当前自带的 `skill` 可用以下参数列出可加载的 Skill。

```json
{"query": "list all", "purpose": "查看本次会话可以加载哪些技能"}
```

把 `query` 换成目录里的完整 ID 即可读取正文。加载成功后客户端会收到工具列表变更通知，可以重新列举工具。只有常驻工具时，Skill 目录返回空数组。字段错误或工具不可用时，先读返回的 `isError` 和结构化错误，再按字段路径修正调用。工具返回的分页游标按各工具 Schema 原样传递。

## 从宿主发布

宿主可以先配置专用 `ToolAdapter` 的插件选择和服务，再把它交给 `AdapterMCPServer(adapter)` 并调用 `await server.run_stdio()`。每个连接独占适配器。取消正在执行的调用或断开连接会结束该工具会话；重新连接后由宿主重新应用已保存的选择。服务不会重放之前的调用。
