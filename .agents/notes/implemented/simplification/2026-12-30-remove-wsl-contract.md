# Agent Note: 删除 WSL 专属操作契约

Status: implemented

## 设计决定

删除工具层按函数名 `wsl` 自动选择操作契约和认定执行工具的逻辑，不保留兼容开关、旧常量导出或名称回退。[操作分支](../../../../src/agent_org/harness/capabilities/tools/operation_contracts.py)只读取工具显式声明的 `tool_operation_schemas`。

## 原因与影响

内置目录没有 WSL 工具。利用名称为普通函数附加执行、读取、终止和列举会话的规则，会让同名函数的实际签名与发布的接口不一致，也违反[基础设施不承担插件专用逻辑的约束](../../../../documents/core-guidelines/general.md#g12)。外部插件如果依赖该隐式约定，需要自行声明输入字段。

## 验证

[独立适配器测试](../../../../tests/test_tool_adapter.py)在修改前复现了同名函数的参数被覆盖。修改后，普通函数按自身签名发布和调用，旧版命令参数被拒绝。显式声明操作的工具仍能按分支校验、重组参数和调用。
