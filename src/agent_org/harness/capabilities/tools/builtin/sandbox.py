"""装配沙箱工具，按调用隔离凭证，函数体仅能访问当前受限接口。"""
from collections.abc import Callable
from functools import wraps
from inspect import signature
from threading import get_ident
from typing import Protocol

from agent_org.sandbox import operations
from agent_org.sandbox.session import unbound_tool
from .arguments import Reply


class Invoke(Protocol):
    """接入层为单次调用提供的内部沙箱通道。"""

    def __call__(self, action: str, arguments: dict[str, object], *, auth: str | None) -> Reply:
        """转发实际动作及凭证，例如 invoke('list_jobs', {}, auth=sid)。"""
        ...


def bind_sandbox_tool(entry: Callable) -> Callable:
    """为声明了沙箱后端的 entry 生成独立包装器，不持有会话或凭证。

    例如 bind_sandbox_tool(read_file) 只发布路径和分页参数。每次派发只允许
    一个沙箱动作，避免同一调用编号下产生多个无法独立核实的副作用。
    """
    if {'auth', 'invoke', 'sandbox'}.intersection(signature(entry).parameters):
        raise ValueError('沙箱工具只能声明业务参数')

    @wraps(entry)
    def function(**arguments: object) -> object:
        raise RuntimeError('TOOL_RUNTIME_REQUIRED')

    def execute(context: Invoke | None, auth: str | None, args: dict[str, object]) -> object:
        """进入时绑定当前入口，退出后即使上下文被复制也不能复用它。"""
        owner = get_ident()
        active = True
        used = False

        def request(action: str, fields: dict[str, object]) -> Reply:
            nonlocal used
            if not active or get_ident() != owner:
                raise RuntimeError('沙箱入口仅在本次同步调用内有效')
            if used:
                raise RuntimeError('当前工具调用只支持一次沙箱操作')
            used = True
            send = unbound_tool if context is None else context
            return send(action, fields, auth=auth)

        try:
            with operations._bind(request):
                return entry(**args)
        finally:
            active = False
            context = None
            auth = None

    function.__dict__.pop('_tool_backend', None)
    function.runtime_invoke = execute
    function.requires_sandbox = True
    function.accepts_auth = True
    # 执行前无法从自定义工具的参数名推断哪些值会被提交给进程。
    function.redact_arguments = True
    # 等待或审批期间可以归还整个 Agent 的名额。其余同批调用在安全边界排队。
    function.scheduling_barrier = True
    return function
