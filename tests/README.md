# 架构回归与隔离环境

从仓库根目录运行，先准备 [Python 依赖](../src/agent_org/harness/requirements.txt)。测试使用临时目录、模拟服务和固定模型响应。Windows 原生用例会修改临时工作区的权限并启动真实子进程，运行前检查下方[环境要求](#windows-沙箱)。核对测试输出中的失败与跳过项。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
python -s -m unittest discover -s tests -v
```

## 能力层边界

执行 `python -s tests/check_capabilities.py` 单独检查整个能力包，失败会给出路径和行号。全量回归还运行[依赖与实例测试](test_capability_boundaries.py)和[共享插件与快照测试](test_capability_packages.py)。前者覆盖违规源码反例、逐个组件冷启动、旧工厂接口缺失、旧身份回调不执行和同域并发构造，后者使用临时 YAML、受控工厂和固定模型响应。[MCP 用例](test_mcp_client.py)和[沙箱回放](test_sandbox_harness.py)还检查真实定义与调用入口捕获的对象。

[检查脚本](check_capabilities.py)解析包括条件分支和类型注解的语法树，限制上层依赖、同级组件访问和协调器调用。按语法节点计算，协调器最多 10 个方法、85 条语句、单方法 8 个分支节点，其他类上限分别为 15、120 和 16。超过上限须审查职责划分。运行时检查追踪闭包、绑定方法、默认参数、偏函数及持有的数据，不遍历模块全局表和解释器栈。静态分析不能证明任意动态代码和运行时注入都满足约束，新增组件与反射调用需复核[依赖方向](../documents/architecture.md#能力层必须遵循的原则)。

## 宿主与工具

| 检查范围 | 用例与边界 |
| --- | --- |
| 独立调用 | [工具适配器](test_tool_adapter.py)仅用内存函数验证目录、结果配对、按调用号透传凭证及异常信息隔离。 |
| 工具声明 | [装饰器](test_tool_decorator.py)覆盖同一操作的不同工具名、动态注册、并发隔离、单次操作、三种协议、输入脱敏和旧回执。[参数默认值](test_tool_defaults.py)对照严格示例与普通参数。[Windows 实机测试](test_sandbox_manager.py)的 `test_decorated_file_operations` 验证自定义路径和同批覆盖冲突。 |
| 独立沙箱接入 | [模拟会话](test_independent_sandbox_tools.py)覆盖八个包装器的业务参数、调用号、同批凭证和版本、短编号、独立并发、退出清理和受控读图。[真实会话](test_sandbox_manager.py)的 `test_direct_tool_session` 在临时工作区验证缺凭证拒绝及授权读写。 |
| 初始化、归属和回收 | [宿主生命周期](test_host.py)核对启动次序、启动失败回滚、同名重开和关闭期间的初始化。[能力管理器](test_capability_manager.py)核对 Worker 隔离与跨宿主挂载拒绝。 |
| 作用域与快照 | [共享工具](test_shared_tools.py)核对同名工具和调用号隔离、跨域拒绝、回合互斥、准备顺序和失败、撤权、重绑、在途批次收尾、清理异常和三种模型协议的结果配对。 |
| 开关与参数 | [工具作用域](test_tool_scope.py)核对配置回滚与会话停用检查隔离。[目录插件](test_capability_packages.py)覆盖工厂资源回收、拒绝卸载后重试与快照失效。`test_single_validation_and_format_recovery` 监测 `contracts.validate_call`，缺参与纠正两次调用共检查两次，只有纠正项进入钩子。[工具作用域](test_tool_scope.py)还覆盖同名重挂、间接依赖撤销和不受影响的同批调用。 |
| 取消与纠错 | [工具作用域回放](test_tool_scope.py)在达到纠错上限前取消缺参调用，核对取消回执和中断检查点。同批中途取消时保留此前的格式拒绝，连续真实缺参则按上限停止并保存失败检查点。 |
| Skill 与内置工具 | [目录发现](test_skill_catalog.py)、[内置工具](test_internal_tools.py)和[正文交付](test_skill_delivery.py)核对插件开关、文件位置、混合批次中的用途要求、配套工具激活、重读和旧记录恢复。 |

## 会话与后台作业

[工具作用域](test_tool_scope.py)核对历史路径归属、旧实例写入拒绝及整批结果先于事件保存。[固定报价回放](test_sandbox_harness.py)的 `replay_metrics` 使用固定响应，依次读取报价、保存报价、启动检查和读取输出，首次启动故意漏掉 `timeout_ms`。`test_fixed_protocol_replay` 要求四个动作中三个首次合法，纠正一次、重复启动零次、任务完成一次、模型请求六次。权限拒绝单独核对，耗时和字节数没有固定断言。回放不能证明真实模型的工具选择或纠错效果。

| 场景 | 测试断言与边界 |
| --- | --- |
| 报价等待审批，纪要写草稿 | [双事项重启测试](test_sandbox_manager.py)直接调用宿主工具。报价等待批准写入“统一含税”时，纪要可写草稿。重启并显式恢复后，原调用号取回报价结果，无需再次审批。纪要模拟发送单独被拒，未实际发送。 |
| 只有一个 Agent 名额 | [调度回放](test_sandbox_harness.py)让报价进入 `WAITING_TOOL`，纪要完成一个模型回合。报价收到插话后继续，原作业仍运行。 |
| 快照、写入条件与权限 | [批次钩子测试](test_shared_tools.py)核对准备失败和撤权。[沙箱回放](test_sandbox_harness.py)核对参数拒绝、只读拒绝、读取确认及同批写入使用原版本。 |
| 跳页、暂停、重绑与重启 | [编号和投递回放](test_sandbox_harness.py)核对跨 Agent 隔离、乱序确认、截断内容不推进游标、原启动只执行一次，以及旧编号失效和历史补送。 |
| 后台交互与静默 | [通知回放](test_sandbox_harness.py)核对重复提醒间隔和过期静默。[Windows 原生联调](test_sandbox_harness_native.py)使用 PowerShell、临时 PSHost 程序集和离线模型，核对一次提醒、答复输出及同一静默事件只解除一次等待。 |

`test_quotes_and_minutes_restart` 由测试显式重开两个 Worker、挂载并恢复绑定。它覆盖审批、沙箱回执和任务隔离，不能证明 Router 能派工、保存业务决定、自动唤醒任务或实际发送邮件。

## MCP 客户端

- [客户端回归](test_mcp_client.py)使用 stdio 报价夹具和回环 HTTP 服务，覆盖探测、目录分页、选择与停用、未变勾选项保留原调用资格、配置序列化后重新应用、用途冲突、枚举拒绝、业务续读、目录通知、旧快照拒绝、多个服务和 Worker 的隔离、权限收紧及连接失败。
- 慢请求用例主动中断等待。断线用例检查临时回执的写入次数，显式重连并恢复会话后，按业务编号查询原操作。测试没有直接触发调用期限耗尽，也没有模拟宿主进程自动恢复服务配置。
- 模型回放用模拟 HTTP 响应核对 [ProtocolModel](../src/agent_org/harness/model/protocol_model.py) 发出的工具字段、调用 ID 和下一次请求中的回执。[严格参数编解码](../src/agent_org/harness/capabilities/tools/strict_codec.py) 在 MCP 用例中只做独立往返断言。现有用例未验证严格模式端到端传输或真实模型效果。

## Windows 沙箱

仅运行沙箱用例时使用下列命令。实机用例在临时工作区设置 ACL、启动命令和编译测试程序集。完整覆盖两个执行器需要 PowerShell 7 和 Windows PowerShell 5.1。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
python -s -m unittest discover -s tests -p "test_sandbox*.py" -v
```

| 要验证的边界 | 隔离用例 |
| --- | --- |
| 三种权限模式、跨工作区删除拒绝、子进程权限、环境继承与配置校验、自定义 Host 语言模式 | [Windows 进程权限矩阵](test_sandbox_process_boundary.py) |
| 完整与部分读取、两会话竞争写入、链接和目录变化、事务结果未知、授权补偿与清理 | [文件与授权回归](test_sandbox_files.py) |
| 输入、输出续读、明确交互、静默、超时、取消及进程组退出待确认 | [进程与故障注入](test_sandbox_processes.py) |
| 一次性审批、降权后原文件保护、重绑失败与清理重试、正常和异常重启、报价与纪要的独立授权 | [管理器与恢复回归](test_sandbox_manager.py) |
| 目录独立于沙箱绑定、凭证缺失与错代、通用钩子隔离、冻结写入条件、短编号、输出送达、暂停及重启后的历史回执 | [Harness 模拟与协议回放](test_sandbox_harness.py) |
| 自定义 PowerShell Host 的真实交互、通知、答复与静默等待 | [Harness 原生联调](test_sandbox_harness_native.py) |
