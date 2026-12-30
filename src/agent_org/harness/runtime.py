'''装配 Worker 的会话服务，管理回合、取消和资源回收。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from . import configuration
from .worker_plugins import PluginBindings
from .plugin_access import PluginAccess
from .capabilities.plugins.legacy import LegacyBinding, load_local
from .capabilities.sources import DirectoryEntry
from .worker_skills import SkillState
from .worker_dispatch import BatchHandler
from .capabilities.tools.contracts import SkillRequest, SkillSpec, ToolSpec, tool_spec
from .worker_dispatch import ToolExtensions
from .capabilities.tools.plugins import ToolPluginManifest
from .capabilities.tools.registry import ToolNamespace
from .tool_scope import SandboxHook, ToolNotes, ToolScope, WorkerSnapshot

if TYPE_CHECKING:
    from agent_org.sandbox import SandboxManager
    from .capabilities import CapabilityManager
    from .mcp_services import MCPServices
    from .sandbox_tools import SandboxTools
    from .worker_tools import WorkerTools


class WorkerRuntime:
    '''宿主给单个 Worker 装配的运行环境。例如 state = host.open_worker('报价')。'''

    def __init__(
        self,
        worker_id: str,
        capabilities: CapabilityManager,
        engine: WorkerTools,
        max_workers: int,
        claim_history: Callable[[WorkerRuntime, Path], None],
        *,
        skills: Sequence[SkillSpec] = (),
        plugins: Mapping[str, bool] | None = None,
        allowed_skills: Collection[str] | None = None,
        allowed_plugins: Collection[str] | None = None,
        allowed_builtins: Collection[str] | None = None,
        runtime_services: object | None = None,
        sandbox_skill_tools: Mapping[str, Sequence[Callable]] | None = None,
    ) -> None:
        '''由 host.open_worker('报价') 创建。装配失败只撤销当前 Worker 的私有资源。'''
        self.capabilities: CapabilityManager = capabilities
        self.engine: WorkerTools = engine
        self._claim_history: Callable[[WorkerRuntime, Path], None] = claim_history
        self.worker_id: str = worker_id
        # 每个 Worker 只派生自己的工具作用域，共享宿主传入的公共定义。
        self.scope: ToolScope = ToolScope(self, capabilities.registry.fork(), max_workers)
        self._lock = self.scope._lock
        self._close_lock = Lock()
        self._cleanup: ExitStack = ExitStack()
        self._interruptors: set[Callable[[], None]] = set()
        self._turn_cancel: Callable[[], None] | None = None
        self._task_key: tuple[str, str] | None = None
        self._mcp: MCPServices | None = None
        self.sandbox_tools: SandboxTools | None = None
        self._detach_hook: Callable[[], None] | None = None
        self.context_directory: Path | None = None
        self.context_facts: Callable[[], dict[str, object]] | None = None
        self.image_inputs_enabled: bool = False
        self.runtime_services: object | None = runtime_services
        self.allowed_skills: frozenset[str] | None = (
            None if allowed_skills is None else frozenset(allowed_skills)
        )
        self.allowed_plugins: frozenset[str] | None = (
            None if allowed_plugins is None else frozenset(allowed_plugins)
        )
        self.allowed_builtins: frozenset[str] | None = (
            None if allowed_builtins is None else frozenset(allowed_builtins)
        )
        access = PluginAccess(
            capabilities.plugins.entries, self.allowed_plugins, self.allowed_skills,
        )
        excluded = frozenset()
        if self.allowed_builtins is not None:
            excluded = capabilities.builtin_names - self.allowed_builtins
        self.plugins: PluginBindings = PluginBindings(self.scope, access, excluded)
        self.skills: SkillState = SkillState(self, access)
        self._cleanup.callback(self.plugins.close)
        self._cleanup.callback(self.skills.close)
        try:
            if sandbox_skill_tools:
                if runtime_services is None:
                    raise ValueError('Sandbox Skill tools require Worker runtime services')
                self.skills.bind_skill_tools(
                    {
                        key: tuple(tool_spec(f, plugin_id=key) for f in values)
                        for key, values in sandbox_skill_tools.items()
                    }
                )
            for plugin in capabilities.session_plugins:
                self.add_cleanup(self.install_local(plugin))
            if skills:
                self.add_cleanup(self.register_skills(skills))
            if plugins is not None:
                self.configure_plugins(plugins)
        except BaseException:
            self.close()
            raise

    @property
    def closed(self) -> bool:
        '''查询新调用是否已停止。例如 if state.closed 时不再发布工具。'''
        return self.scope.closed

    @property
    def run_id(self) -> str | None:
        '''返回当前回合标识。例如在 state.turn 内取得 state.run_id。'''
        return self.scope.run_id

    def bind_history(self, path: Path) -> None:
        '''向会话层登记唯一的历史路径。例如 state.bind_history(journal)。'''
        self._claim_history(self, path)

    def attach_mcp(self, services: MCPServices) -> None:
        '''原子保留服务位置。例如初始化时调用 state.attach_mcp(services)。'''
        with self._lock:
            if self.closed or self._mcp is not None:
                raise ValueError('MCP_SERVICE_SCOPE_UNAVAILABLE')
            self._mcp = services

    def detach_mcp(self, services: MCPServices) -> None:
        '''只解除当前服务自己的位置。例如初始化失败时调用 detach_mcp(services)。'''
        with self._lock:
            if self._mcp is services:
                self._mcp = None

    def attach_sandbox(self, manager: SandboxManager, *, auth: str) -> SandboxTools:
        """挂载 manager 管理的会话，关键字 auth 是宿主持有的本代凭证。

        先核对归属和在途调用，再安装批次入口。跨事项、旧代未关闭或工具繁忙时
        拒绝切换。返回的 SandboxTools 由本运行时在关闭时释放。
        例如 bound = state.attach_sandbox(manager, auth=sid) 挂载指定会话。
        """
        from .sandbox_tools import SandboxTools

        session = manager.session(auth)
        scope = self.scope
        if session.binding.agent_id != self.worker_id:
            raise ValueError('SANDBOX_WORKER_MISMATCH')
        with self._lock:
            if scope.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            protected = {
                spec.name for spec in scope.registry.specs()
                if getattr(spec.function, 'uses_binding_reader', False)
                or getattr(spec.function, 'requires_sandbox', False)
            }
            if scope.busy(protected):
                raise ValueError('PLUGIN_BUSY: 请在沙箱调用完成后更换绑定。')
            task = (session.binding.project_id, session.binding.task_id)
            if self._task_key is not None and self._task_key != task:
                raise ValueError('SANDBOX_TASK_MISMATCH')
            previous = self.sandbox_tools
            if previous is not None:
                if not previous.session.closed:
                    raise ValueError('SANDBOX_ALREADY_BOUND')
                self._release_sandbox()
            bound = SandboxTools(session)
            with ExitStack() as rollback:
                rollback.callback(bound.close)
                bound.install(self.registry.specs())
                self._detach_hook = scope.install_hook(SandboxHook())
                rollback.pop_all()
            self.sandbox_tools = bound
            self._task_key = task
            if previous is None:
                # 只登记一次，重绑后通过当前引用发出中断，避免保留旧绑定。
                def interrupt() -> None:
                    '''回合取消时调用 interrupt()，解除当前代的等待。'''
                    if self.sandbox_tools is not None:
                        self.sandbox_tools.interrupt()

                self.add_cleanup(self._release_sandbox, interrupt=interrupt)
            return bound

    def _release_sandbox(self) -> None:
        if self._detach_hook is not None:
            self._detach_hook()
            self._detach_hook = None
        if self.sandbox_tools is not None:
            self.sandbox_tools.close()

    @contextmanager
    def turn(self, cancel: Callable[[], None]) -> Iterator[None]:
        """独占同一 Worker 的回合，关闭时通知该回合。例如 with state.turn(session.request_cancel)。"""
        with self._lock:
            if self.closed or self._turn_cancel is not None:
                raise RuntimeError('WORKER_TURN_UNAVAILABLE')
            self._turn_cancel = cancel
            self.scope.run_id = uuid4().hex
        try:
            yield
        finally:
            with self.scope._drained:
                self._turn_cancel = None
                self.scope.run_id = None
                self.scope.step_id = None
                self.scope._drained.notify_all()

    def request_cancel(self) -> None:
        """停止本 Worker 的新派发并唤醒在途调用。例如 state.request_cancel()。"""
        with self._lock:
            self.scope.closed = True
            cancel = self._turn_cancel
        if cancel is not None:
            cancel()
        self.interrupt_calls()

    def interrupt_calls(self) -> None:
        '''通知支持中断的服务取消在途调用。示例：Worker 停止当前回合时调用。'''
        with self._lock:
            callbacks = tuple(self._interruptors)
        for callback in callbacks:
            callback()

    def add_cleanup(
        self,
        callback: Callable[[], None],
        *,
        interrupt: Callable[[], None] | None = None,
    ) -> None:
        '''登记运行时资源与可选中断入口。示例：state.add_cleanup(close, interrupt=cancel)。'''
        with self._lock:
            if self.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            self._cleanup.callback(callback)
            if interrupt is not None:
                self._interruptors.add(interrupt)
                self._cleanup.callback(self._interruptors.discard, interrupt)

    def close(self) -> None:
        '''停止接收调用，等批次和回合结算后释放私有资源。例如由 host.close_worker 调用。'''
        self.request_cancel()
        with self.scope._drained:
            if not self.scope._drained.wait_for(
                lambda: self.scope._batches == 0 and self._turn_cancel is None,
                configuration.SESSION_DRAIN_TIMEOUT_SECONDS,
            ):
                raise TimeoutError('WORKER_CLEANUP_PENDING')
        with self._close_lock:
            with self._lock:
                cleanup = self._cleanup.pop_all()
            cleanup.close()
            with self._lock:
                self.scope.registry.release()
                self.scope.hooks = ()
                self.sandbox_tools = None
                if self.scope._cleanup_error is not None:
                    raise RuntimeError('WORKER_CLEANUP_UNCONFIRMED') from self.scope._cleanup_error

    def get_tools(self) -> list[Callable]:
        """取得全部已登记和启用的函数。例如 state.get_tools() 不查询沙箱。"""
        with self._lock, self.capabilities.domain.lock:
            return self.available_tools()

    def available_tools(self) -> list[Callable]:
        """在作用域锁内应用开关、上层策略和输入扩展。"""
        hidden = self.plugins.hidden(self.active_skill_ids)
        functions = [
            spec.function for spec in self.scope.registry.specs()
            if spec.name not in self.scope.disabled and spec.name not in hidden
        ]
        policy = getattr(self, 'execution_policy', None)
        if policy is not None and getattr(policy, 'id', None) not in self.extensions:
            functions = policy.tools(functions)
        return self.scope.extensions.tools(functions)

    def describe_tools(self) -> ToolNotes:
        """核对插件成员并提取说明。工具目录不依赖环境查询。"""
        self.plugins.validate_members()
        return ToolNotes(
            skills=self.skills.loaded(),
            catalog=tuple(
                (i['id'], i['description']) for i in self.skills.get_skill_descriptions()
            ),
        )

    def tool_context(self, function: Callable, target: object | None) -> object | None:
        """组合 function 需要的宿主输入，target 为本次准入获得的后端入口。

        例如文件工具只取得目标调用入口。截图另外需要目录与开关，挂载后不可回退本地。
        """
        if getattr(function, 'uses_binding_reader', False):
            from .capabilities.tools.builtin.common.view_image import (
                ScreenshotReader, ScreenshotSource,
            )

            if self.sandbox_tools is not None and target is None:
                raise RuntimeError('沙箱截图读取入口已撤销')
            return ScreenshotSource(
                self.context_directory, self.image_inputs_enabled,
                cast(ScreenshotReader | None, target),
            )
        return target

    def resolve_request(self, function: Callable, content: object) -> object:
        '''处理当前已准入定义 function 返回的内部请求，普通结果原样返回。

        例如 resolve_request(skill, request) 按本会话权限读取正文。远端请求还需核对登记身份。
        '''
        if getattr(function, 'loads_skills', False) and isinstance(content, SkillRequest):
            return self.read_skill(content.name, include_location=True)
        ticket = getattr(function, 'remote_ticket', None)
        if ticket is not None:
            from .capabilities.mcp.remote_tools import RemoteRequest

            if isinstance(content, RemoteRequest):
                services = self._mcp
                if services is None or ticket != content.ticket:
                    raise ValueError('MCP_TOOL_UNAVAILABLE')
                return services.invoke(content)
        return content

    def environment_for(self, snapshot: WorkerSnapshot) -> str:
        """单独生成本步的环境说明。例如 state.environment_for(snapshot)，未挂载返回空串。"""
        bound = self.sandbox_tools
        if bound is None:
            return ''
        return bound.model_description(snapshot.specs)

    def validate_catalog(self) -> WorkerSnapshot:
        '''只试算配置和说明，不切换模型步骤。例如插件装配后调用 state.validate_catalog()。'''
        snapshot = self.scope.snapshot(publish=False)
        snapshot.instructions()
        return snapshot

    # 由运行时负责工具配置，调用方不必直接访问各个会话服务。
    @property
    def active_skill_ids(self) -> frozenset[str]:
        '''保存检查点时读取 state.active_skill_ids。'''
        return self.skills.active_skill_ids

    def install_local(
        self, entry: DirectoryEntry, content: str | None = None,
    ) -> Callable[[], None]:
        """装配显式目录的私有入口。entry 为可信清单，content 可选，用于校验配套正文。

        例如 undo = state.install_local(entry)，撤销时同步释放导入资源。
        """
        offer = load_local(entry, shared=False)
        if offer is None:
            raise ValueError('TOOL_PLUGIN_ENTRY_REQUIRED')
        with ExitStack() as rollback:
            rollback.callback(offer.release)
            if offer.bind is not None:
                offer.bind(LegacyBinding(self.worker_id))
            if content is not None:
                self.skills.validate_content(content, offer.specs)
            if entry.manifest is None:
                remove = self.register_tools(offer.specs)
            else:
                remove = self.register_plugin(
                    entry.manifest, offer.specs, before_disable=offer.before_disable,
                )
            rollback.callback(remove)
            return rollback.pop_all().close

    def register_plugin(
        self,
        manifest: ToolPluginManifest,
        tools: Sequence[ToolSpec | Callable],
        *,
        before_disable: Callable[[], None] | None = None,
        lazy_tools: Sequence[ToolSpec | Callable] = (),
        skill_ids: Sequence[str] = (),
    ) -> Callable[[], None]:
        '''装配插件。例如 remove = state.register_plugin(manifest, specs)。'''
        return self.plugins.register_plugin(
            manifest,
            tools,
            before_disable=before_disable,
            lazy_tools=lazy_tools,
            skill_ids=skill_ids,
        )

    @property
    def registry(self) -> ToolNamespace:
        """读取作用域中的共享入口。例如 state.registry。"""
        return self.scope.registry

    @property
    def extensions(self) -> ToolExtensions:
        """读取作用域中的共享入口。例如 state.extensions。"""
        return self.scope.extensions

    def register_tools(self, functions: Sequence[ToolSpec | Callable]) -> Callable[[], None]:
        '''注册本 Worker 的私有工具。例如 remove = state.register_tools([echo])，
        调用 remove() 只撤销本次注册，不影响其他 Worker 的同名工具。
        '''
        return self.scope.register_tools(functions)

    def add_batch_hook(
        self,
        tool_ids: Collection[str],
        prepare: BatchHandler,
    ) -> Callable[[], None]:
        """委派给 scope。示例 state.add_batch_hook({'host.echo'}, prepare)。"""
        return self.scope.add_batch_hook(tool_ids, prepare)

    def replace_tool_set(self, old: Sequence[ToolSpec], new: Sequence[ToolSpec]) -> None:
        '''原子替换本 Worker 中同一来源的工具。例如 state.replace_tool_set(old, ()) 撤下该组。'''
        return self.scope.replace_tool_set(old, new)

    def configure_plugins(
        self,
        enabled: Mapping[str, bool],
        *,
        legacy_tools: Mapping[str, bool] | None = None,
    ) -> None:
        """委派给 plugins。示例 state.configure_plugins({'builtin.skills': False})。"""
        self._configure(enabled, legacy_tools)

    def _configure(
        self, enabled: Mapping[str, bool] | None, tools: Mapping[str, bool] | None,
    ) -> None:
        # 试算失败不能丢失已读状态。提交和撤销本地绑定使用同一把锁。
        with self._lock, self.capabilities.domain.lock:
            with self.plugins.configure(enabled, legacy_tools=tools) as retired:
                self.validate_catalog()
            self.skills.forget(retired)

    def configure_tools(self, enabled: Mapping[str, bool]) -> None:
        """委派给 plugins。示例 state.configure_tools({'echo': False})。"""
        self._configure(None, enabled)

    def restrict_tools(
        self,
        allowed: Collection[str],
        *,
        transform: Callable[[Callable], Callable] | None = None,
    ) -> None:
        """委派给 plugins。示例 state.restrict_tools(['skill'])。"""
        return self.plugins.restrict_tools(allowed, transform=transform)

    def register_skills(self, skills: Sequence[SkillSpec]) -> Callable[[], None]:
        """委派给 skills。示例 state.register_skills([skill])。"""
        return self.skills.register_skills(skills)

    def bind_skill_tools(self, bindings: Mapping[str, Sequence[ToolSpec]]) -> None:
        """委派给 skills。示例 state.bind_skill_tools(bindings)。"""
        return self.skills.bind_skill_tools(bindings)

    def release_skill_tools(self, bindings: Mapping[str, Sequence[ToolSpec]]) -> None:
        """委派给 skills。示例 state.release_skill_tools(bindings)。"""
        return self.skills.release_skill_tools(bindings)

    def plugin_details(self) -> dict[str, dict[str, object]]:
        """返回获准目录插件的摘要、成员和绑定。例如 state.plugin_details() 不触发加载。"""
        with self._lock, self.capabilities.domain.lock:
            return self.plugins.details()

    def get_skill_descriptions(self) -> list[dict[str, str]]:
        """委派给 skills。示例 state.get_skill_descriptions()。"""
        return self.skills.get_skill_descriptions()

    def get_skill_path(self, skill_id: str) -> Path:
        """委派给 skills。示例 state.get_skill_path('tax')。"""
        return self.skills.get_skill_path(skill_id)

    def read_skill(self, skill_id: str, *, include_location: bool = False) -> str:
        '''例如 state.read_skill('tax', include_location=True) 为文件型技能附上资源位置。'''
        return self.skills.read_skill(skill_id, include_location=include_location)

    def on_skill_read(self, skill_id: str) -> None:
        """委派给 skills。示例 state.on_skill_read('tax')。"""
        with self._lock, self.capabilities.domain.lock:
            if not any(
                row.gated and row.bindings.get(skill_id)
                for row in self.capabilities.plugins.entries.values()
            ):
                self.skills.on_skill_read(skill_id)
