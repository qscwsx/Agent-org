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


@dataclass(frozen=True)
class LocalContribution:
    '''一次显式导入的工具定义、停用检查和资源释放句柄。'''

    specs: tuple[ToolSpec, ...]
    before_disable: Callable[[], None] | None
    release: Callable[[], None]


def load_local(plugin: DirectoryEntry) -> LocalContribution:
    '''加载可信清单 plugin 指定的工具和可选停用检查，不向模块传入会话。

    例如 offer = load_local(entry)。调用方负责在登记失败或卸载后调用 offer.release()。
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
        if plugin.before_disable and (not callable(hook) or inspect.iscoroutinefunction(hook)):
            raise ValueError('INVALID_PLUGIN_DISABLE_HOOK')
        return LocalContribution(specs, hook, release)
    except BaseException:
        release()
        raise
