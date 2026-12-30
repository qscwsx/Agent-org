'''显式可信目录的旧版实现加载，返回独立的实现和释放句柄。'''
from collections.abc import Callable
from dataclasses import dataclass, replace
import importlib.util
import inspect
import sys
from uuid import uuid4

from ..sources import DirectoryEntry, plugin_file
from ..tools.contracts import ToolSpec, tool_spec
from ..tools.decorators import validate_tool_entry


@dataclass(frozen=True, slots=True)
class LegacyBinding:
    """旧插件可见的只读身份数据。例如 LegacyBinding('报价') 不提供任何操作接口。"""

    worker_id: str


@dataclass(frozen=True)
class LocalContribution:
    '''一次显式导入所得的声明。会话绑定由调用方完成。'''

    specs: tuple[ToolSpec, ...]
    bind: Callable[[LegacyBinding], None] | None
    before_disable: Callable[[], None] | None
    release: Callable[[], None]


def load_local(plugin: DirectoryEntry, *, shared: bool) -> LocalContribution | None:
    '''导入 plugin 的可信入口，shared 为真时跳过要求私有绑定的插件。

    例如 result = load_local(entry, shared=True)，非空时由调用方负责 result.release()。
    '''
    # 导入前重新检查路径，避免索引后的路径变动。
    if plugin.registry_path is None:
        raise ValueError('TOOL_PLUGIN_ENTRY_REQUIRED')
    plugin_file(plugin.root, plugin.registry_path)
    module_name = f"_agent_tool_{uuid4().hex}"
    spec = importlib.util.spec_from_file_location(
        module_name,
        plugin.registry_path,
        submodule_search_locations=[str(plugin.registry_path.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load tool entry: {plugin.registry_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module

    def release() -> None:
        for name in tuple(sys.modules):
            if name == module_name or name.startswith(module_name + '.'):
                sys.modules.pop(name, None)

    try:
        spec.loader.exec_module(module)
        bind = getattr(module, "bind_tool_adapter", None)
        if shared and (bind or plugin.before_disable):
            # 兼容插件可能在模块变量中保存会话；只在所属 Worker 中绑定。
            release()
            return None
        if bind is not None and (
            not inspect.isfunction(bind) or inspect.iscoroutinefunction(bind)
        ):
            raise TypeError("bind_tool_adapter must be a synchronous Python function")
        functions = []
        for name in plugin.function_names:
            function = getattr(module, name)
            validate_tool_entry(function)
            functions.append(function)
        instructions = {
            name: plugin_file(plugin.root, path).read_text(encoding='utf-8')
            for name, path in plugin.instructions
        }
        dependencies = dict(plugin.dependencies)
        specs = tuple(
            replace(
                tool_spec(function, plugin_id=plugin.id),
                instructions=instructions.get(function.__name__, ''),
                requires_tools=dependencies.get(function.__name__, ()),
            )
            for function in functions
        )
        hook = getattr(module, plugin.before_disable) if plugin.before_disable else None
        return LocalContribution(specs, bind, hook, release)
    except BaseException:
        release()
        raise
