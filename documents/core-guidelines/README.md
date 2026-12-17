# Agent-org 编码规范

以下要求适用于后续新增和修改的代码。先阅读通用规范，再阅读本次改动涉及的分组。点击规则编号可直接查看具体要求。

- [G：通用规范](general.md)
  - [G.1：复用已有实现，按需修改](general.md#g1)
  - [G.2：避免没有实际故障依据的防御性编程](general.md#g2)
  - [G.3：限定 SHA-256 的使用场景](general.md#g3)
  - [G.4：明确接口类型](general.md#g4)
  - [G.5：在源文件开头说明用途](general.md#g5)
  - [G.6：用中文说明代码并同步更新注释](general.md#g6)
  - [G.7：提供类、函数和主要接口的调用示例](general.md#g7)
  - [G.8：按结构换行、缩进并控制行宽](general.md#g8)
- [PY：Python 规范](python.md)
  - [PY.1：明确标注参数、返回值、类属性和数据结构的类型](python.md#py1)
  - [PY.2：在文件开头编写中文模块文档字符串](python.md#py2)
- [B：后端规范](backend.md)
  - 相关要求见项目指南中的工具注册与运行参数配置。
- [D：数据交换规范](data-exchange.md)
  - 暂无规则，后续补充。
- [P：提示词规范](prompt.md)
  - 相关要求见项目指南中的工具描述与提示词规则。
- [F：前端规范](frontend.md)
  - [F.1：开发注释和调用示例不进入用户界面](frontend.md#f1)
  - [F.2：按要求移除页面并保留后端接口](frontend.md#f2)
