"""声明同步工具的执行服务。模块导入时不注册工具，不读取宿主配置或持有凭证。"""
from collections.abc import Callable
import inspect
from typing import Literal, TypeVar, overload

_F = TypeVar('_F', bound=Callable)


@overload
def tool(function: _F, /, *, backend: Literal['sandbox'] | None = None) -> _F: ...


@overload
def tool(
    function: None = None, /, *, backend: Literal['sandbox'] | None = None,
) -> Callable[[_F], _F]: ...


def tool(
    function: _F | None = None, /, *, backend: Literal['sandbox'] | None = None,
) -> _F | Callable[[_F], _F]:
    """保留 function 的业务签名，在注册时按 backend 装配执行入口。

    function 是同步函数，省略时返回装饰器。关键字 backend 默认 None，普通函数
    可以省略装饰器。仅支持 sandbox 执行服务，其他值抛出 ValueError。
    例如 @tool(backend="sandbox") 修饰的函数可返回 sandbox.read_file(path)。
    """
    if backend not in (None, 'sandbox'):
        raise ValueError('不支持的工具后端')

    def declare(entry: _F) -> _F:
        if not inspect.isfunction(entry) or inspect.iscoroutinefunction(entry):
            raise TypeError('工具入口必须是同步函数')
        if backend == 'sandbox':
            if getattr(entry, 'runtime_invoke', None) is not None:
                raise ValueError('工具已有运行时入口')
            setattr(entry, '_tool_backend', backend)
            setattr(entry, 'requires_sandbox', True)
        return entry

    return declare if function is None else declare(function)


def prepare_tool(entry: Callable) -> Callable:
    """装配单个已登记的声明，例如 prepare_tool(read_file) 创建本宿主的包装器。"""
    if getattr(entry, '_tool_backend', None) == 'sandbox':
        from .builtin.sandbox import bind_sandbox_tool

        return bind_sandbox_tool(entry)
    return entry
