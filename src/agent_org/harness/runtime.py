'''装配 Worker 的会话服务，管理回合、取消和资源回收。'''

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING
from uuid import uuid4

from . import configuration
from .capabilities.plugins.manager import PluginBindings
from .capabilities.skills.manager import SkillManager
from .capabilities.tools.batch import BatchHandler
from .capabilities.tools.contracts import SkillSpec, ToolSpec, tool_spec
from .capabilities.tools.extensions import ToolExtensions
from .capabilities.tools.plugins import ToolPluginManifest
from .capabilities.tools.registry import ToolNamespace
from .capabilities.tools.scope import ToolScope
from .capabilities.tools.snapshot import ToolNotes, ToolSnapshot

if TYPE_CHECKING:
    from agent_org.sandbox import SandboxManager
    from .capabilities import CapabilityManager
    from .capabilities.mcp.client import MCPServices
    from .sandbox_tools import SandboxTools
    from .capabilities.tools.adapter import ToolAdapter


class WorkerRuntime:
    '''宿主给单个 Worker 装配的运行环境。例如 state = host.open_worker('报价')。'''

    def __init__(
        self,
        worker_id: str,
        capabilities: CapabilityManager,
        claim_history: Callable[[WorkerRuntime, Path], None],
        *,
        skills: Sequence[SkillSpec] = (),
        plugins: Mapping[str, bool] | None = None,
        runtime_services: object | None = None,
        sandbox_skill_tools: Mapping[str, Sequence[Callable]] | None = None,
    ) -> None:
        '''由 host.open_worker('报价') 创建。装配失败只撤销当前 Worker 的私有资源。'''
        self.capabilities: CapabilityManager = capabilities
        self.engine: ToolAdapter = capabilities.tools
        self._claim_history: Callable[[WorkerRuntime, Path], None] = claim_history
        self.worker_id: str = worker_id
        # 每个 Worker 只派生自己的工具作用域，共享宿主传入的公共定义。
        catalog = capabilities.catalog
        self.scope: ToolScope = ToolScope(self, catalog.registry.fork(), capabilities.max_workers)
        self._lock = self.scope._lock
        self._close_lock = Lock()
        self._cleanup: ExitStack = ExitStack()
        self._interruptors: set[Callable[[], None]] = set()
        self._turn_cancel: Callable[[], None] | None = None
        self._task_key: tuple[str, str] | None = None
        self._mcp: MCPServices | None = None
        self.sandbox_tools: SandboxTools | None = None
        self.context_directory: Path | None = None
        self.context_facts: Callable[[], dict[str, object]] | None = None
        self.image_inputs_enabled: bool = False
        self.runtime_services: object | None = runtime_services
        self.plugins: PluginBindings = PluginBindings(catalog, self)
        self.skills: SkillManager = SkillManager(self)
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
            for plugin in catalog.session_plugins:
                self.plugins.install(plugin)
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
        '''使用可信凭证挂载本代会话。例如 state.attach_sandbox(manager, auth=sid)。'''
        from .sandbox_tools import mount_sandbox

        return mount_sandbox(self, manager, auth=auth)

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
        '''登记适配器资源与可选中断入口。示例：state.add_cleanup(close, interrupt=cancel)。'''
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
                self.scope.binding = None
                self.sandbox_tools = None
                if self.scope._cleanup_error is not None:
                    raise RuntimeError('WORKER_CLEANUP_UNCONFIRMED') from self.scope._cleanup_error

    @contextmanager
    def catalog_view(self) -> Iterator[dict[str, object] | None]:
        """从原绑定取得环境事实，再持短锁检查是否换代。例如构造或复核快照。"""
        while True:
            binding = self.sandbox_tools
            facts = binding.description() if binding is not None else None
            with self._lock:
                if self.sandbox_tools is binding:
                    yield facts
                    return

    def get_tools(self) -> list[Callable]:
        """返回本次可用函数，例如 Worker 初始化时按会话选择绑定模型。"""
        with self.catalog_view() as facts:
            return self.available_tools(facts)

    def available_tools(self, facts: dict[str, object] | None) -> list[Callable]:
        '''使用同一份能力事实筛选目录。例如 snapshot 同步构建模型说明和函数清单。'''
        functions = [
            spec.function
            for spec in self.scope.registry.specs()
            if spec.name not in self.scope.disabled
            and (facts is not None or not getattr(spec.function, 'requires_sandbox', False))
            and (facts is None or self.sandbox_tools.allowed(spec.name, facts))
        ]
        policy = getattr(self, 'execution_policy', None)
        if policy is not None and getattr(policy, 'id', None) not in self.extensions:
            functions = policy.tools(functions)
        return self.scope.extensions.tools(functions)

    def describe_tools(
        self,
        facts: dict[str, object] | None,
        visible: set[str],
    ) -> ToolNotes:
        """用本次可见工具生成介绍数据。例如 describe_tools(facts, {'skill'})。"""
        self.plugins.validate_members()
        return ToolNotes(
            skills=self.skills.loaded(),
            catalog=tuple(
                (i['id'], i['description']) for i in self.skills.get_skill_descriptions()
            ),
            environment=(
                self.sandbox_tools.model_description(facts, visible)
                if facts is not None and self.sandbox_tools is not None
                else ''
            ),
        )

    def validate_catalog(self) -> ToolSnapshot:
        '''只试算配置和说明，不切换模型步骤。例如插件装配后调用 state.validate_catalog()。'''
        snapshot = self.scope.snapshot(publish=False)
        snapshot.instructions()
        return snapshot

    # 保留现有宿主调用方式。各入口显式委派，避免把任意字段转发给共享适配器。
    @property
    def active_skill_ids(self) -> frozenset[str]:
        '''保存检查点时读取 state.active_skill_ids。'''
        return self.skills.active_skill_ids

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
        return self.plugins.configure_plugins(enabled, legacy_tools=legacy_tools)

    def configure_tools(self, enabled: Mapping[str, bool]) -> None:
        """委派给 plugins。示例 state.configure_tools({'echo': False})。"""
        return self.plugins.configure_tools(enabled)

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
        self.skills.on_skill_read(skill_id)
