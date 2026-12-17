# Agent-org 编码规范

适用于仓库中的全部代码和编码准则本身。先读[通用规范](general.md)，再读本次改动涉及的分组。编写或修改规则前先看 [G.9](general.md#g9)。

- [G：通用规范](general.md)
  - [G.9：每条编码规则使用统一格式和稳定编号](general.md#g9)
  - [G.1：复用已有实现，按需修改](general.md#g1)
  - [G.2：根据明确的风险和接口约束实施必要防护](general.md#g2)
  - [G.3：按实际需求选择数据比较与摘要方式](general.md#g3)
  - [G.4：明确接口类型和数据语义](general.md#g4)
  - [G.5：在源文件开头说明用途](general.md#g5)
  - [G.6：用中文说明代码并保持注释准确](general.md#g6)
  - [G.7：在重要接口的定义处写明参数和调用示例](general.md#g7)
  - [G.8：每行最多 100 个字符，按结构换行和缩进](general.md#g8)
  - [G.10：为可以自动判定的新增规则配套检查](general.md#g10)
  - [G.11：只存储必要状态，通过计算获得派生值](general.md#g11)
  - [G.12：基础设施不得实现特定业务或插件的专用逻辑](general.md#g12)
  - [G.13：在系统集成处转换外部数据](general.md#g13)
  - [G.14：用类型排除无效的状态组合](general.md#g14)
  - [G.15：禁止嵌套条件表达式，保持分支清晰](general.md#g15)
  - [G.16：变更外部输入时按旧值的实际影响处理](general.md#g16)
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
