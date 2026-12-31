# Agent Note: 宿主共享工具适配器与批次前置钩子

Status: implemented

## 问题

多个 Worker 如何复用工具定义而各自持有执行身份？同批调用依赖相同的文件版本时，谁在第一项执行前固定条件？本记录日期取自 `689e7f5` 收录的 v1.6.1 原稿（2026-12-11）。原稿第 15.2 节记录了通用批次前置钩子的确认依据。

## 设计决定

1. 每个宿主运行域共享工具调用入口。公共定义由能力管理器装配，Worker 保存私有增量、插件选择、Skill 状态、MCP 连接和沙箱挂载。身份、取消和回收都按 Worker 隔离。[Host](../../../../documents/subsystems/host.md)管理运行时和共享资源的生命周期。
2. 每个模型步骤固定[工具快照](../../../../documents/subsystems/tool-adapter.md#快照与调用资格)。准入前复核归属、步骤、注册身份及当前函数。具体操作继续由[后端独立鉴权](2026-12-07-sandbox-authorization.md)。
3. 循环通过宿主工具入口进入通用批次上下文。可信模块按定义 ID 注册[前置处理器](../../../../documents/subsystems/tool-usage.md#宿主批次前置处理器)，统一准备后再派发。沙箱固定同批写入条件和静默进度。无工具的回复不触发准备，某一处理器失败不阻断无依赖的调用。

## 备选方案与取舍

- [专属实例](../../archived/architecture/2026-12-10-dedicated-tool-adapter.md)重复装配公共定义。直接共享旧实例会串用身份。将可变状态拆出后，宿主可注入同一适配器，独立宿主和回放仍能各自隔离。没有采用全局当前 Worker、进程级单例或全局执行锁。
- v1.6 将沙箱准备直接放在 AgentLoop。增加第二个后端时，循环也要理解其准备语义。v1.6.1 复用批次上下文，增加处理器顺序、失败和清理约束，避免引入事件总线。截图、通知和送达仍由各自的接入层处理。
- 首版保留进程内调用，不引入分布式锁、共享 MCP 连接池或完整的通用工具上下文。[独立工具服务](../../proposed/architecture/2026-12-11-tool-service-ipc.md)是按需评估的备选方案，未纳入已实施范围。

## 影响

[工具适配器的职责与凭证传递](2026-12-16-tool-adapter-boundary.md)延续进程内共享和独立作用域。宿主共享 `WorkerTools`，通用路由不操作 Worker 状态。上层在每次调用时传入凭证，取代包装器从挂载中取值的方式。

`c60d0fe` 交付进程内共享、独立作用域和批次钩子，`142c38e` 移除专属入口。`8e5f6a4` 分离作用域、插件和会话生命周期，`0655534` 由宿主接管 Worker，`a1a5507` 将私有工具变更集中到 Worker。原稿 P0–P5 是迁移建议，不能据此断言交付顺序或所有验收项都已完成。

- 模型发布和本地校验使用同一步定义，旧快照不能在恢复或重绑后获得新权限。原稿建议比对 Skill 版本，[恢复逻辑](../../../../documents/subsystems/worker.md#恢复已读-skill)实际按可用 ID 核对。工具配置和远端连接须由接入方重建。
- 调用号、执行身份和会话凭证分别处理，没有跨后端的统一请求凭证。工具返回、历史写入、[请求送达](../../../../documents/subsystems/background-jobs.md#交互提醒与送达)分别确认。旧调用的外部结果不能由重连或取消推断。
- 回合外的宿主调用也经过批次钩子，但不占沙箱回合名额。准备期间撤权会阻止尚未准入的调用，已准入调用仍须结算。批次清理失败保留原结果并关闭受影响的作用域。

## 验证

[共享工具测试](../../../../tests/test_shared_tools.py)覆盖跨域快照拒绝、准备顺序、同名工具与调用号隔离、准备期间撤权、在途关闭和清理异常。[隔离回归](../../../../tests/README.md)说明环境、夹具和现行检查范围。`689e7f5` 保存原稿全部 15 节，`a42cc80` 保留接口差异、迁移清单和详细核对。下列数据与验收目标只用于追溯。

### 固定报价回放

#### 引入共享适配器

以下是提交 `c60d0fe` 收录的 2026-12-11 单次对照记录。旧版 Skill 目录查询和工具定义已变化，这些数值仅描述当时的隔离负载，不能据此推断当前版本或真实模型的表现。

当时在同一台 Windows 主机和 Python 环境中，对照 `689e7f5` 与共享适配器。两组使用相同权限、固定模型响应、四个业务动作和一次故意缺参，均完成任务。两组首次合法数均为 3/4，各纠正一次，重复启动和权限拒绝均为零。每组请求六次，请求体合计 47,027 字节，其中消息上下文 7,655 字节。耗时依次为 0.439 秒和 0.469 秒。内存取自 `tracemalloc` 在回收临时对象后的单次读数。

| 同时建立三个模拟沙箱 Worker | v1.5 独占适配器 | v1.6.1 共享适配器 |
| --- | ---: | ---: |
| 公共工具累计注册数 | 30 | 10 |
| 建立第一个 Worker 后的 Python 跟踪内存增量 | 104,525 字节 | 135,005 字节 |
| 建立三个 Worker 后的 Python 跟踪内存增量 | 288,724 字节 | 183,609 字节 |
| 一个 Worker 的十个工具发布定义（含 `purpose`） | 7,579 字节 | 7,579 字节 |
| 三个线程合计执行 90 次本地 Skill 目录查询 | 969 次/秒 | 1,459 次/秒 |

#### 共享适配器拆分

以下是 2026-12-12 共享适配器拆分时留下的对照数据，迁移前基线为 `142c38e`。当时在同一台 Windows 机器上使用 Python 3.12.6、模拟服务和相同的固定响应。[replay_metrics](../../../../tests/test_sandbox_harness.py) 回放读取报价、保存报价、启动检查和读取输出，其中首次启动故意缺少 `timeout_ms`。

| 指标 | 迁移前 | 迁移后 |
| --- | ---: | ---: |
| 首次参数合法 | 3/4 | 3/4 |
| 纠错次数 | 1 | 1 |
| 重复启动 | 0 | 0 |
| 回放中的权限拒绝 | 0 | 0 |
| 完成任务 | 1/1 | 1/1 |
| 模型请求 | 6 | 6 |
| 请求体合计（字节） | 47,027 | 47,027 |
| 消息上下文（字节） | 7,655 | 7,655 |
| 单次用时（秒） | 0.578 | 0.542 |

这组历史值只能说明当时固定输入下的结果。当前测试 `test_fixed_protocol_replay` 检查动作数、首次合法数、纠错次数、重复启动、任务完成和请求次数。字节数和耗时没有固定断言，也没有据此评估当前版本或真实模型的表现。权限拒绝由独立用例核对。

### 原验收矩阵与验证缺口

下表按 `97f3b91` 静态核对原稿 A01–A28，保留当时的断言范围和缺口。“覆盖”指存在相应断言，“部分”列出尚缺的组合。不能据此认定所有场景均已通过。A24 属于可选的 P6。

| 场景 | 原验收目标 | 基线覆盖范围与限制 | 可复查的证据 |
| --- | --- | --- | --- |
| A01 三个 Worker | 适配器对象身份相同。常驻工具只注册一次。Worker/绑定身份各自唯一 | 部分。两个报价身份和一个纪要身份共用公共函数，检查了适配器身份。未统计注册次数，也未同时挂载三个真实绑定。 | [test_catalog_visibility_revisions_and_restart](../../../../tests/test_shared_tools.py) |
| A02 不同开关、扩展、严格模式 | 捕获实际模型 `tools`。各自仅看到所选工具、正确字段，B Schema 不被 A 改写 | 部分。可见集、激活隔离与严格示例各有用例，缺双 Worker 同时抓取不同扩展及严格模式请求的组合。 | [test_worker_isolation](../../../../tests/test_capability_manager.py)、[test_examples_and_companion_tool](../../../../tests/test_skill_delivery.py) |
| A03 越域与伪造凭证 | 本地拒绝。后端执行次数为 0。不能跨会话解析代理 | 覆盖私有定义在另一域不可见、跨域快照被拒、伪造 `auth` 不触发后端。 | [test_explicit_scope](../../../../tests/test_tool_scope.py)、[test_schema_permissions_and_limits](../../../../tests/test_sandbox_harness.py) |
| A04 停用后再启用或同名重挂 | 旧调用拒绝，新快照才可使用。无隐式替换定义 | 覆盖重新启用、撤下并重注册、卸载插件后拒绝旧快照。 | [test_catalog_visibility_revisions_and_restart](../../../../tests/test_shared_tools.py)、[test_revoke_and_retry](../../../../tests/test_capability_packages.py) |
| A05 并发撤权 | 明确准入先后。禁用后未准入调用不发送，已准入调用按原回执与取消策略结算 | 覆盖准备期间禁用阻止派发、已准入的长调用返回原结果及关闭等待。 | [test_hook_order_failure_and_late_revocation、test_close_drains_only_admitted_worker](../../../../tests/test_shared_tools.py) |
| A06 只读与可写交错 | A 写拒绝、文件不变。B 在正确工作区写成功。凭证不串用 | 部分。并发场景用模拟绑定区分拒写与成功，Windows 实盘场景按先后顺序重绑。 | [test_shared_sandbox_interleaving](../../../../tests/test_shared_tools.py)、[test_host_owned_binding_and_stale_snapshot](../../../../tests/test_sandbox_manager.py) |
| A07 旧凭证和迟到审批 | 沙箱拒绝。绝不回退默认 Session。旧审批不授予新代次权限 | 部分。缺失、错误、过期凭证均有拒绝断言。迟到同意在暂停收尾时返回，尚未收尾时重绑被阻止。 | [test_host_owned_binding_and_stale_snapshot、test_approval_pause_and_independent_minutes](../../../../tests/test_sandbox_manager.py) |
| A08 原生命令与截图 | 原生隔离阻止越界。view_image 与实际模型截图读取均执行授权检查 | 部分。只读写删、跨目录删除、截图路径、请求投影和暂停后读取分别受测，缺绑定后跨目录截图的完整模型请求用例。 | [test_write_rename_delete_and_cross_workspace_protection](../../../../tests/test_sandbox_process_boundary.py)、[test_view_image](../../../../tests/test_internal_tools.py)、[test_screenshot_policy](../../../../tests/test_sandbox_manager.py) |
| A09 同版改写与批内重复写 | 只有符合原版本契约的写成功。冲突返回、无静默覆盖。批次预期版本不被刷新掩盖 | 部分。模拟批次核对两个写入条件一致，文件后端检查旧版本冲突。未组合两个真实 Worker 同读后并发覆盖。 | [test_read_observation_and_frozen_batch](../../../../tests/test_sandbox_harness.py)、[test_atomic_pages_conflict_and_unknown_commit](../../../../tests/test_sandbox_files.py) |
| A10 等待时另一事项推进 | A 释放相应 Agent 名额。B 可运行。无全局工具锁跨越等待 | 部分。单名额下验证等待作业时纪要继续。审批场景通过直接调用验证并行，未单独断言调度器归还审批名额。 | [test_wait_releases_agent_slot_and_accepts_interjection](../../../../tests/test_sandbox_harness.py)、[test_quotes_and_minutes_restart](../../../../tests/test_sandbox_manager.py) |
| A11 相同短编号、分页和迟到回执 | 仅本 Worker 可控制自己作业。连续游标按原回执推进。旧代次不能操作新作业 | 覆盖独立的作业 1、跳页和截断不误推游标、旧编号失效与重启前结果补送。 | [test_mapping_and_contiguous_output_delivery、test_restart_expires_objects_and_keeps_pending_result](../../../../tests/test_sandbox_harness.py) |
| A12 插话与主动暂停 | A 仅收到自己的插话/回执且保持主动暂停。B 不被取消。A 不因 B 完成而自动恢复 | 部分。等待中插话、另一回合完成及暂停恢复分别有断言，未组合验证 B 的迟到完成事件无法唤醒已暂停的 A。 | [test_wait_releases_agent_slot_and_accepts_interjection、test_pause_resume_original_result](../../../../tests/test_sandbox_harness.py) |
| A13 同名 MCP 服务 | 各自远端请求只到所属账户。服务端收到正确业务参数，无本机 auth | 覆盖两个独立测试回执文件各自计数。另有协议回放核对远端只收到业务参数、模型请求无本机凭证。 | [test_shared_worker_service_scopes、test_worker_round_trip](../../../../tests/test_mcp_client.py) |
| A14 MCP 目录刷新或停用 | A 旧快照不能发送，B 不断连、不丢目录或回执。其他服务不受影响 | 部分。刷新拒绝旧快照、同域其他服务继续运行、关闭一个 Worker 后另一个同名服务继续可用分别受测。 | [test_refresh、test_independent_services、test_shared_worker_service_scopes](../../../../tests/test_mcp_client.py) |
| A15 远端执行后断联 | 原调用显示结果未知。恢复后授权只读查询确认。服务端发送计数仍为 1。无查询能力则报告待核实 | 部分。模拟断线后结果未知，通知中断后恢复并显式查询，原动作计数为一。中断点在历史写入后，未覆盖落盘前崩溃和无查询工具的完整交互。 | [test_interrupt_and_uncertain_outcome、test_restored_worker_queries_original_receipt](../../../../tests/test_mcp_client.py) |
| A16 关闭仍有在途调用的 Worker | A 无新派发。其 MCP、私有状态与绑定正确清理。B 工具与沙箱正常。迟到结果不串会话 | 部分。在途长工具、外部绑定的审批等待和同名 MCP 连接分别受测，未合并验证所有资源及迟到结果。 | [test_close_drains_only_admitted_worker](../../../../tests/test_shared_tools.py)、[test_unmount_while_approval_is_pending](../../../../tests/test_sandbox_manager.py)、[test_shared_worker_service_scopes](../../../../tests/test_mcp_client.py) |
| A17 降权和共享授权 | 按原撤销策略确认 A 的实际边界，B 的合法引用不会被 A 提前回收 | 部分。未确认进程组退出时阻止降权重绑，释放写者后仍可核对共享读者。未组合在途可写命令与第二个同区 Worker。 | [test_unknown_cleanup_blocks_new_binding](../../../../tests/test_sandbox_manager.py)、[test_low_token_shared_grant_and_cleanup](../../../../tests/test_sandbox_files.py) |
| A18 同用途、不同审批动作 | 审批 action/目标准确。允许读取、拒绝终止后作业继续。不串用审批 | 覆盖同一作业、相同 `purpose` 下允许读输出、拒绝取消，随后检查作业仍在运行。 | [test_approval_distinguishes_read_and_cancel](../../../../tests/test_sandbox_manager.py) |
| A19 重启并恢复两个 Worker | 共享注册表只重建一次。工具选择和 Skill 分别恢复。不恢复已撤销授权。原调用按原历史配对一次 | 部分。报价口径文件和纪要模拟发送的独立授权有重启用例，另有单 Worker 的 Skill 与归属恢复。未证明宿主自动恢复两套开关和连接。 | [test_quotes_and_minutes_restart](../../../../tests/test_sandbox_manager.py)、[test_catalog_visibility_revisions_and_restart](../../../../tests/test_shared_tools.py) |
| A20 凭证与环境 | 内部沙箱凭证、共享服务管理凭证不泄露。既有环境全继承风险单独验证和处理，不视为已解决 | 部分。核对模型请求和远端参数，虚构环境变量会被子进程继承。未覆盖全部日志或证明秘密已隔离。 | [test_worker_round_trip](../../../../tests/test_mcp_client.py)、[test_environment_inheritance](../../../../tests/test_sandbox_process_boundary.py) |
| A21 宿主关闭与异常退出 | 新派发被拒绝。关闭幂等。未核实调用保留恢复线索。无未受控清理与公共资源提前释放 | 部分。覆盖重复关闭、初始化与关闭并发、清理待核实后的重试。另有重绑中断后的恢复，不能外推到任意进程崩溃。 | [test_catalog_visibility_revisions_and_restart](../../../../tests/test_shared_tools.py)、[test_shutdown_during_worker_setup](../../../../tests/test_host.py)、[test_host_retries_pending_session、test_restart_at_rebind_and_one_time_call](../../../../tests/test_sandbox_manager.py) |
| A22 插件装卸与长调用 | 无跨 Worker 状态污染、死锁。快照一致。资源引用安全释放，普通工具可继续 | 覆盖卸载后旧快照失效、在途调用阻止卸载和调用结束后重试，以及长工具阻塞时另一 Worker 继续调用。 | [test_revoke_and_retry、test_inflight_unload](../../../../tests/test_capability_packages.py)、[test_close_drains_only_admitted_worker](../../../../tests/test_shared_tools.py) |
| A23 原生、回放与三协议 | v1.5 的本地/MCP 业务 Schema、结果、审批、钩子、严格编码、回执及模型请求兼容。无新的越权和重复副作用 | 部分。Windows 原生交互有环境条件，固定回放含注入缺参，三协议用 `echo` 检查发布与配对。未逐协议组合本机、MCP、严格传输、审批与恢复。 | [test_native_notification_input_and_quiet_wait](../../../../tests/test_sandbox_harness_native.py)、[test_fixed_protocol_replay](../../../../tests/test_sandbox_harness.py)、[test_three_protocols](../../../../tests/test_shared_tools.py) |
| A24 IPC | 只存在一个权威派发服务。正确关联响应、拒绝伪造。未知结果先核实，不盲目重放 | 未实现。Host 在同一进程构造 Worker，PowerShell 子进程和 MCP 服务进程均不能验证拟议的工具服务。 | [Host.open_worker](../../../../src/agent_org/host/application.py) |
| A25 每批准备次数 | 沙箱相关批次仅准备一次且在首个依赖调用前完成。普通批次不执行无关沙箱准备。无工具调用不触发。原调用结果正确配对 | 部分。同批写条件和空调用返回已有断言。实现按匹配的注册项进入处理器，无工具回复提前返回。缺沙箱、纯普通及无工具三类路径的统一计数断言。 | [test_read_observation_and_frozen_batch](../../../../tests/test_sandbox_harness.py)、[test_hook_order_failure_and_late_revocation](../../../../tests/test_shared_tools.py) |
| A26 第二个准备处理器 | 只修改宿主装配和模块自身即可接入。两个适用处理器按确定顺序结算后才派发。AgentLoop 不导入或直接调用具体后端准备方法 | 覆盖两个模拟处理器依注册顺序准备、业务执行、逆序清理。[循环](../../../../src/agent_org/harness/agent_loop/loop.py) 只调用通用批次入口来准备工具。 | [test_hook_order_failure_and_late_revocation](../../../../tests/test_shared_tools.py) |
| A27 失败、取消、重绑与非法参数 | 必要准备失败的相关调用实际执行次数为 0。未通过预校验的调用不进入准备。原调用结果正确配对并清理临时数据。无新权限替换、无跨会话取消，B 正常运行 | 部分。准备异常阻止依赖项，非法参数不进入钩子，清理失败保留原结果。取消和重绑用例在准备完成、派发之前触发，未在处理器内部阻塞时触发。 | [test_hook_order_failure_and_late_revocation、test_cancel_during_sandbox_preparation_and_rebind、test_cleanup_keeps_original_result](../../../../tests/test_shared_tools.py)、[test_single_validation_and_format_recovery](../../../../tests/test_tool_scope.py) |
| A28 交错准备与撤权 | 每批使用各自固定的准备数据。派发前再次核对工具有效性。禁用后未准入调用不得发送。不重复准备，不覆盖其他批次预期版本，不在全局锁内等待准备 | 部分。相同调用号跨域并发、准备中禁用、单步格式校验分别受测，缺兼容路径切换时两个批次的版本与准备次数联合断言。 | [test_shared_sandbox_interleaving、test_hook_order_failure_and_late_revocation](../../../../tests/test_shared_tools.py)、[test_single_validation_and_format_recovery](../../../../tests/test_tool_scope.py) |

### 讨论依据

- [Python threading 官方文档](https://docs.python.org/3/library/threading.html)介绍线程共享内存与同步原语，用于讨论共享适配器和缩短持锁时间。
- [Python multiprocessing 官方文档](https://docs.python.org/3/library/multiprocessing.html)介绍进程通信和序列化，解释进程间的对象共享限制。
- [OWASP Authorization Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html)讨论默认拒绝、逐请求验证权限、最小权限与授权回归测试。
- [MCP 2025-11-25 Cancellation](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation)说明取消与请求 ID 的关联。发出取消时远端操作可能已经完成。
