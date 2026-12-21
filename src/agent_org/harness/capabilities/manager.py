'''为应用宿主装配共享能力目录和 Worker 工具入口，按需接入已有 Worker 的 MCP 服务。'''

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .. import configuration
from .tools.builtin import register_builtins
from .tools.loading import ToolCatalog
from .tools.operation_contracts import operation_schemas
from .tools.schema import cache_public_input

if TYPE_CHECKING:
    from ..runtime import WorkerRuntime
    from .mcp.client import MCPServices
    from ..worker_tools import WorkerTools
    from .tools.scope import ToolScope


class CapabilityManager:
    '''宿主共享的能力入口。例如 manager = CapabilityManager(host.owns_scope)，
    manager.tools.snapshot(state=quote) 取得已注册 Worker 的快照。'''

    def __init__(
        self,
        owns_scope: Callable[[ToolScope], bool],
        skills_directory: str | Path | None = None,
        *,
        max_workers: int = configuration.PLUGIN_TOOL_WORKERS,
        functions: Sequence[Callable] | None = None,
    ) -> None:
        '''从包内清单和宿主给定的可信来源建立公共目录，失败时撤销已完成的注册。

        示例：CapabilityManager(host.owns_scope, functions=[echo]) 使用显式常驻函数。
        '''
        # 仅宿主创建管理器时加载 Worker 入口，读取协议和工具契约无需初始化运行时。
        from ..worker_tools import WorkerTools

        if type(max_workers) is not int or max_workers < 1:
            raise ValueError('max_workers must be a positive integer')
        self.max_workers: int = max_workers
        self.tools: WorkerTools = WorkerTools(owns_scope)
        self.catalog: ToolCatalog = ToolCatalog(skills_directory, functions)
        try:
            # 显式函数或旧目录替换常驻项，沙箱定义始终从包内清单取得。
            register_builtins(
                self.catalog,
                include_common=skills_directory is None and functions is None,
            )
            for spec in self.catalog.registry.specs():
                function = spec.function
                if not operation_schemas(function) and not hasattr(function, 'mcp_input_schema'):
                    cache_public_input(function)
        except BaseException:
            self.catalog.close()
            raise

    def open_mcp(self, state: WorkerRuntime) -> MCPServices:
        '''为指定 Worker 创建 MCP 客户端。例如 open_mcp(state).configure(selection)。'''
        from .mcp.client import MCPServices

        # MCPServices 核对运行域，并将连接清理登记到所属 Worker。
        return MCPServices(self.tools, state=state)

    def close(self) -> None:
        '''宿主收回所有 Worker 后释放公共定义。例如 manager.close()。'''
        self.catalog.close()
