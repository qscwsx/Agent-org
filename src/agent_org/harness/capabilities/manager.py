'''提供宿主的能力管理入口，统一创建共享适配器并按 Worker 装配会话能力。'''

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .. import configuration

if TYPE_CHECKING:
    from ..runtime import WorkerRuntime
    from .mcp.client import MCPServices
    from .tools.adapter import ToolAdapter
    from .tools.contracts import SkillSpec


class CapabilityManager:
    '''一个宿主共享一套工具定义，插件选择、Skill 状态和 MCP 连接归各 Worker 所有。

    示例：manager = CapabilityManager()，state = manager.open_worker('报价')，
    manager.tools.snapshot(state=state) 取得本步快照。宿主退出时调用 manager.close()。
    '''

    def __init__(
        self,
        skills_directory: str | Path | None = None,
        *,
        max_workers: int = configuration.PLUGIN_TOOL_WORKERS,
        functions: Sequence[Callable] | None = None,
    ) -> None:
        '''装配共享工具。例如 CapabilityManager(functions=[echo]) 使用显式常驻函数。'''
        # 仅宿主创建管理器时加载适配器，读取协议和工具契约无需初始化运行时。
        from .tools.adapter import ToolAdapter

        self.tools: ToolAdapter = ToolAdapter(
            skills_directory, max_workers=max_workers, functions=functions
        )

    def open_worker(
        self,
        worker_id: str,
        *,
        skills: Sequence[SkillSpec] = (),
        plugins: Mapping[str, bool] | None = None,
        runtime_services: object | None = None,
        sandbox_skill_tools: Mapping[str, Sequence[Callable]] | None = None,
    ) -> WorkerRuntime:
        '''按宿主指定的身份装配 Worker，返回可交给会话的运行状态。

        例如 open_worker('纪要', plugins={'builtin.view_image': False}) 只关闭该 Worker
        的截图入口。装配失败时释放本次创建的作用域，允许宿主用同一身份重新创建。
        '''
        state = self.tools.open_worker(
            worker_id,
            runtime_services=runtime_services,
            sandbox_skill_tools=sandbox_skill_tools,
        )
        try:
            if skills:
                state.add_cleanup(state.register_skills(skills))
            if plugins is not None:
                state.configure_plugins(plugins)
            return state
        except BaseException:
            self.tools.close_worker(state)
            raise

    def open_mcp(self, state: WorkerRuntime) -> MCPServices:
        '''为指定 Worker 创建 MCP 客户端。例如 open_mcp(state).configure(selection)。'''
        from .mcp.client import MCPServices

        # MCPServices 核对运行域，并将连接清理登记到所属 Worker。
        return MCPServices(self.tools, state=state)

    def close_worker(self, state: WorkerRuntime) -> None:
        '''只释放指定 Worker 的资源。例如 close_worker(state) 后其他 Worker 仍可运行。'''
        self.tools.close_worker(state)

    def close(self) -> None:
        '''释放所有剩余 Worker 及公共定义。例如宿主退出时调用 manager.close()。'''
        self.tools.close()
