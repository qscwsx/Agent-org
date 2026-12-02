# Agent-org 的 Python Worker 参考源码

这份快照取自 `F:\computer\Penetration_agent\project\src`，保留原包名 `penetration_agent` 和目录结构，供后续移植时对照。53 个 Python 文件均已与来源逐一核对 SHA-256。将本目录的 `src` 加入 Python 模块搜索路径即可导入。

| 后续要看的部分 | 入口 |
| --- | --- |
| Worker 执行一轮、保存检查点、恢复会话 | [ConversationSession.run 和 restore](src/penetration_agent/harness/session.py) |
| 模型输出如何触发工具，以及何时结束一轮 | [AgentLoop](src/penetration_agent/harness/agent_loop/loop.py) |
| 为一个 Worker 显式注册本次可用的业务函数 | [ToolAdapter.from_functions](src/penetration_agent/harness/tools/adapter.py) |
| 接入模型协议和可取消的流式响应 | [ProtocolModel](src/penetration_agent/harness/model/protocol_model.py) 和 [CancellableStream](src/penetration_agent/harness/model/cancellable_stream.py) |

**运行依赖。** 上游声明 Python 3.11 及以上。这份源码用到的第三方包和上游版本范围见 [requirements.txt](requirements.txt)。

**已验证的范围。** 在 Python 3.12 下使用本地模拟模型响应，报价 Worker 调用一次业务工具后询问税费口径并退出。第二个进程恢复同一会话，收到“按含税价”后从历史结果读出 113，工具调用次数为零。两个进程加载的 `penetration_agent` 模块均来自此目录。真实模型和 Agent-org 的派工、待确认事项及侧栏留待后续联调。
