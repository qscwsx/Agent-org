"""包装文件、命令和作业工具，只接收本次调用的沙箱入口与凭证。"""
from collections.abc import Callable

from agent_org.harness import configuration as cfg
from agent_org.sandbox.session import unbound_tool
from ..contracts import runtime_tool
from ..schema import function_to_tool
from .arguments import Invoke


def sandbox_arguments(invoke: Invoke | None, auth: str | None) -> dict[str, object]:
    """入口由可信调用方提供。未指定目标时交给沙箱的无绑定入口，凭证原样传递。"""
    return {'invoke': unbound_tool if invoke is None else invoke, 'auth': auth}


def bind_sandbox_tool(entry: Callable) -> Callable:
    """为清单中的 entry 隐藏执行入口和凭证，返回可直接登记的公开定义。

    例如 bind_sandbox_tool(read_file) 只发布路径和分页参数。每次执行时
    由调用方提供对应沙箱的 Invoke，注册时不捕获凭证或会话。
    """
    function = runtime_tool(entry, ('invoke', 'auth'), sandbox_arguments)
    function.requires_sandbox = True
    if entry.__name__ == 'powershell' and not cfg.JOB_NO_CHANGE_ENABLED:
        schema = function_to_tool(function)['function']['parameters']
        schema['properties'].pop('no_change_timeout_seconds')
        function.mcp_input_schema = schema
    # 等待或审批期间可以归还整个 Agent 的名额。其余同批调用在安全边界排队。
    function.scheduling_barrier = True
    return function
