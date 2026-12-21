# Agent Note: 沙箱工具只声明业务参数

Status: proposed

## 问题

以 [read_file](../../../../src/agent_org/harness/capabilities/tools/builtin/filesystem/read_file.py) 为例，模型只需提供路径和可选的分页参数，工具作者还要声明 `invoke` 和 `auth`，在函数末尾转交凭证。每个工具都要重复这一约定，容易漏传或传错。

## 已确定的方向

沙箱工具的业务函数只声明模型可提供的业务字段，函数体不接触调用入口或凭证。工具通过声明标识目标后端，包装层在每次调用时取得可信入口、原调用号和本次凭证，调用后端并返回结果。`purpose` 等框架扩展继续由扩展层处理。

以下是接口示意，装饰器拼写和业务参数转换方式尚未确定。

```python
@tool(backend="sandbox")
def read_file(path: str, offset: int = 0, max_bytes: int | None = None):
    return {"path": path, "offset": offset, "max_bytes": max_bytes}
```

[工具直接使用沙箱接口](../../implemented/architecture/2026-12-20-sandbox-tool-dependencies.md)解决如何脱离 Worker 取得调用入口。本议题另行处理业务函数签名和包装层的分工，沿用[逐次传递凭证](../../implemented/architecture/2026-12-16-tool-adapter-boundary.md)的约束。

## 风险与验收

1. 核对业务函数签名和源码，确保没有 `invoke`、`auth` 或手动转交凭证的逻辑。保留原有参数约束、默认值、说明及模型可见 Schema。
2. 同一工具并发服务两个调用方，即使调用号相同，也只能使用各自的入口和凭证。禁止在注册时捕获会话凭证，普通工具不得收到沙箱凭证。
3. 缺少或误用凭证时仍由沙箱给出结果。模型伪造的内部参数不能覆盖可信输入。保留写入条件、作业编号转换和结果配对，确保一次业务调用只执行一次。
