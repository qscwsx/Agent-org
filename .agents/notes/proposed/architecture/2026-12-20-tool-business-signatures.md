# Agent Note: 沙箱工具只声明业务参数

Status: proposed

## 问题

以 [read_file](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py) 为例，模型只需提供路径和可选的分页参数，工具作者还要声明 `invoke` 和 `auth`，在函数末尾转交凭证。每个工具都要重复这一约定，容易漏传或传错。

## 已确定的声明方式

采用 `@tool(backend="sandbox")` 标记由沙箱执行的工具。函数只声明模型可提供的业务参数、类型、默认值和说明，函数体写 `...`。工具作者无需组装参数字典、声明 `invoke` 或传递 `auth`。

以下是已选定的接口示意，装饰器尚未实现。示例省略了 `max_bytes` 和字段约束，实际迁移须保留[现有分页接口](../../../../documents/subsystems/windows-sandbox.md#沙箱工具与权限操作)。

```python
@tool(backend="sandbox")
def read_file(path: str, offset: int = 0):
    """读取指定文件。"""
    ...
```

包装层根据声明绑定已校验的业务参数并补齐默认值，在每次调用时取得可信入口、原调用号和本次凭证，调用沙箱并返回后端结果。占位函数体不参与执行。普通函数仍执行自己的函数体，返回字典时按业务结果处理。`purpose` 等扩展字段继续由框架提取。

[工具直接使用沙箱接口](../../implemented/architecture/2026-12-20-sandbox-tool-dependencies.md)解决如何脱离 Worker 取得调用入口。本议题另行处理业务函数签名和包装层的分工，沿用[逐次传递凭证](../../implemented/architecture/2026-12-16-tool-adapter-boundary.md)的约束。

## 后端声明的边界

`backend="sandbox"` 表示工具需要沙箱服务。工具声明不指定操作系统、解释器或会话，也不授予权限。由 Host 检测运行平台并加载适用实现是后续方案。具体后端的安装、选择及切换另行讨论。

待确定的是[内置工具装配](../../../../src/agent_org/harness/capabilities/tools/builtin/__init__.py)如何核对装饰器声明与沙箱的 [TOOL_OPERATIONS](../../../../src/agent_org/sandbox/session.py) 权限映射。当前装配代码依靠映射识别沙箱工具，沙箱也用它查找操作权限。

## 风险与验收

1. 核对业务函数签名和源码，确保没有 `invoke`、`auth` 或手动转交凭证的逻辑。保留原有参数约束、默认值、说明及模型可见 Schema。
2. 同一工具并发服务两个调用方，即使调用号相同，也只能使用各自的入口和凭证。禁止在注册时捕获会话凭证，普通工具不得收到沙箱凭证。
3. 缺少或误用凭证时仍由沙箱给出结果。模型伪造的内部参数不能覆盖可信输入。保留写入条件、作业编号转换和结果配对，确保一次业务调用只执行一次。
4. 用同一组输入比对八个沙箱工具迁移前后交给后端的参数及回执。省略 `offset` 时，`read_file` 使用默认值 `0`。同批 `write_file` 准备和执行使用同一路径，普通工具返回的字典不会触发后端调用。
