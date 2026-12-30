'''由应用宿主启动共享组件，创建 Worker 运行时，维护身份归属和资源回收顺序。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING
from threading import Condition, Lock, RLock

from agent_org.harness import configuration
from agent_org.harness.capabilities import CapabilityManager
from agent_org.harness.capabilities.domain import CapabilityDomain
from agent_org.harness.capabilities.plugins.manager import PluginFactory
from agent_org.harness.capabilities.tools import SkillSpec
from agent_org.harness.worker_tools import WorkerTools
from agent_org.harness.tool_scope import ToolScope
from agent_org.harness.context.history import HistoryBindings
from agent_org.harness.runtime import WorkerRuntime
from agent_org.router import Router
from agent_org.sandbox import ApprovalPort, SandboxError, SandboxManager, SessionBinding


if TYPE_CHECKING:
    from agent_org.harness.mcp_services import MCPServices


DEFAULT_SANDBOX_DIRECTORY: Path = Path.home() / '.agent-org' / 'sandbox'


class Host:
    '''每个应用实例的启动入口，独占 Worker 名册、历史归属和共享组件的生命周期。

    例如 host = Host(sandbox_directory=private_dir)，quote = host.open_worker('报价')，
    host.tools.snapshot(state=quote) 取得本步接口，退出时 host.close()。
    '''

    def __init__(
        self,
        *,
        sandbox_directory: Path | None = DEFAULT_SANDBOX_DIRECTORY,
        approval: ApprovalPort | None = None,
        skills_directory: str | Path | None = None,
        functions: Sequence[Callable] | None = None,
        max_workers: int = configuration.PLUGIN_TOOL_WORKERS,
        plugin_factories: Mapping[str, PluginFactory] | None = None,
    ) -> None:
        '''先建立宿主状态，再初始化共享能力、沙箱和 Router。失败时按相反顺序清理。

        关键字 sandbox_directory 默认为私有状态目录，None 关闭沙箱，approval 为可选审批端。
        skills_directory 和 functions 可选，指定旧目录或常驻函数。max_workers 为正整数，
        默认取配置。plugin_factories 按目录插件 ID 提供受信工厂，默认不导入插件脚本。
        例如 Host(sandbox_directory=None) 用于无需本机沙箱的隔离测试。
        启动宿主不会自动创建业务任务、发起模型请求或授权任何工作区。
        '''
        self._lock = RLock()
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError('max_workers must be a positive integer')
        self.max_workers: int = max_workers
        self._shutdown_lock = Lock()
        self._opened: Condition = Condition(self._lock)
        self._opening: set[str] = set()
        self._workers: dict[str, WorkerRuntime] = {}
        self._pending_sessions: dict[str, str] = {}
        self._history: HistoryBindings = HistoryBindings()
        self._stopping: bool = False
        self.closed: bool = False
        self.sandbox: SandboxManager | None = None
        with ExitStack() as rollback:
            self.tools: WorkerTools = WorkerTools(self.owns_scope)
            self.capabilities: CapabilityManager = CapabilityManager(
                CapabilityDomain(), skills_directory,
                plugin_factories=plugin_factories,
                functions=functions,
            )
            rollback.callback(self.capabilities.close)
            if sandbox_directory is not None:
                self.sandbox = SandboxManager(sandbox_directory, approval=approval)
                rollback.callback(self.sandbox.shutdown)
            self.router: Router = Router()
            rollback.callback(self.router.close)
            self.router.start()
            rollback.pop_all()

    def open_mcp(self, state: WorkerRuntime) -> MCPServices:
        """给已登记的 state 挂载一个 MCP 客户端，跨宿主或重复挂载时拒绝。

        例如 services = host.open_mcp(quote)，关闭 quote 时自动回收连接。
        """
        from agent_org.harness.mcp_services import MCPServices

        return MCPServices(self.tools, state=state)

    def owns_scope(self, scope: ToolScope) -> bool:
        '''按对象身份核对已登记的作用域。例如 host.owns_scope(quote.scope)。'''
        with self._lock:
            current = self._workers.get(scope.worker_id)
            return (
                not self._stopping
                and current is not None
                and current is scope.context
                and current.scope is scope
            )

    def _claim_history(self, state: WorkerRuntime, path: Path) -> None:
        '''独占会话路径。例如 _claim_history(quote, journal) 拒绝跨 Worker 复用。'''
        with self._lock:
            if not self.owns_scope(state.scope):
                raise ValueError('WORKER_SCOPE_MISMATCH')
            self._history.claim(state.worker_id, path)

    def open_worker(
        self,
        worker_id: str,
        *,
        skills: Sequence[SkillSpec] = (),
        plugins: Mapping[str, bool] | None = None,
        allowed_skills: Collection[str] | None = None,
        allowed_plugins: Collection[str] | None = None,
        allowed_builtins: Collection[str] | None = None,
        binding: SessionBinding | None = None,
        runtime_services: object | None = None,
        sandbox_skill_tools: Mapping[str, Sequence[Callable]] | None = None,
    ) -> WorkerRuntime:
        '''按需创建并登记独立的 Worker 运行状态，完成初始化后才允许工具调用。

        worker_id 必填且不能重用活动身份。关键字 skills 默认空，plugins 可选，设置初始开关。
        allowed_skills、allowed_plugins、allowed_builtins 分别限制独立技能 ID、插件 ID 和内置
        工具名。默认 None 沿用可用目录，空集合禁止整类，开关不能放宽上限。binding 默认为空，
        runtime_services 和 sandbox_skill_tools 可选，为显式目录提供私有服务与配套工具。
        例如 host.open_worker('报价', skills=[guide], binding=quote_binding) 只为报价
        注册流程并绑定指定工作区。装配失败时撤销本次创建的资源，允许复用该身份。
        '''
        with self._lock:
            if (
                self._stopping
                or not isinstance(worker_id, str)
                or not worker_id.strip()
                or worker_id in self._workers
                or worker_id in self._opening
            ):
                raise ValueError('WORKER_SCOPE_UNAVAILABLE')
            self._opening.add(worker_id)
        try:
            # 插件回调与沙箱绑定可以阻塞。只在宿主锁内保留身份，其他 Worker 继续工作。
            with ExitStack() as rollback:
                state = WorkerRuntime(
                    worker_id,
                    self.capabilities,
                    self.tools, self.max_workers,
                    self._claim_history,
                    skills=skills,
                    plugins=plugins,
                    allowed_skills=allowed_skills,
                    allowed_plugins=allowed_plugins,
                    allowed_builtins=allowed_builtins,
                    runtime_services=runtime_services,
                    sandbox_skill_tools=sandbox_skill_tools,
                )
                rollback.callback(state.close)
                if binding is not None:
                    if binding.agent_id != worker_id:
                        raise ValueError('SANDBOX_WORKER_MISMATCH')
                    if self.sandbox is None:
                        raise ValueError('SANDBOX_UNAVAILABLE')
                    session = self.sandbox.open_session(binding)
                    rollback.callback(self._close_session, session.session_id)
                    state.attach_sandbox(self.sandbox, auth=session.session_id)
                with self._lock:
                    if self._stopping:
                        raise RuntimeError('HOST_STOPPING')
                    self._workers[worker_id] = state
                    rollback.pop_all()
                    return state
        finally:
            with self._opened:
                self._opening.remove(worker_id)
                self._opened.notify_all()

    def _close_session(self, session_id: str) -> None:
        '''释放已结束事项的绑定。例如 _close_session(sid) 失败时保留待核实状态。'''
        if self.sandbox is not None and self.sandbox.close_session(session_id) != 'closed':
            raise SandboxError('CLEANUP_PENDING', '沙箱绑定尚未完全释放')

    def close_worker(self, state: WorkerRuntime) -> None:
        '''结束一个 Worker 及其宿主沙箱绑定。例如 host.close_worker(quote) 保留纪要。'''
        self._release_worker(state, preserve=False)

    def _release_worker(self, state: WorkerRuntime, *, preserve: bool) -> None:
        '''先等待在途操作，再解除归属。例如 preserve=True 时由沙箱统一保存可恢复绑定。'''
        with self._lock:
            if self._workers.get(state.worker_id) is not state:
                if state.engine is self.tools and state.closed:
                    return
                raise ValueError('WORKER_SCOPE_MISMATCH')
            # state.close() 会卸载绑定。若后端返回待清理，重试必须继续核实同一会话。
            bound = state.sandbox_tools
            if not preserve and bound is not None and bound.session.manager is self.sandbox:
                self._pending_sessions[state.worker_id] = bound.session.session_id
            session_id = self._pending_sessions.get(state.worker_id)
        state.close()
        if session_id is not None:
            self._close_session(session_id)
        with self._lock:
            if self._workers.get(state.worker_id) is state:
                self._pending_sessions.pop(state.worker_id, None)
                self._history.release(state.worker_id)
                del self._workers[state.worker_id]

    def close(self) -> None:
        '''按依赖顺序关闭整个宿主。例如 host.close() 保留沙箱重启所需的授权引用。

        先停止接收任务和新调用，逐个中断 Worker，等待在途初始化退出。
        任一 Worker 尚未清理完毕时保留公共资源，供宿主重试收尾。
        '''
        with self._shutdown_lock:
            if self.closed:
                return
            with self._lock:
                self._stopping = True
                workers = tuple(self._workers.values())
            self.router.close()
            for state in workers:
                state.request_cancel()
            with self._opened:
                if not self._opened.wait_for(
                    lambda: not self._opening,
                    configuration.SESSION_DRAIN_TIMEOUT_SECONDS,
                ):
                    raise TimeoutError('WORKER_STARTUP_PENDING')
            with ExitStack() as remaining:
                for state in workers:
                    remaining.callback(self._release_worker, state, preserve=True)
            if self.sandbox is not None:
                self.sandbox.shutdown()
            self.capabilities.close()
            self.closed = True

    def __enter__(self) -> Host:
        '''进入宿主生命周期。例如 with Host() as host。'''
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        '''离开 with 块时执行 host.close()，保留业务异常。'''
        self.close()
