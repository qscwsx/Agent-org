'''定义宿主目录插件的清单、贡献和资源生命周期。'''
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
import inspect
from threading import Event
from typing import TypeVar

from .contracts import ToolInfo, ToolSpec

_Resource = TypeVar('_Resource')


@dataclass(frozen=True)
class ToolPluginManifest:
    '''声明插件 ID、名称和简介。例如 ToolPluginManifest('files', '文件', '读取文件')。

    version 默认 '1'。tools 和 skills 默认为空，分别列出声明的工具和技能。
    '''

    id: str
    name: str
    description: str
    version: str = '1'
    tools: tuple[ToolInfo, ...] = ()
    skills: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolContribution:
    '''工厂返回的工具与停用检查。例如 ToolContribution(tools=(echo,))。

    tools 默认为空。可选关键字 before_disable 必须是同步函数，抛错时保留登记。
    技能与工具的绑定由目录清单提供。
    '''

    tools: tuple[ToolSpec | Callable, ...] = ()
    before_disable: Callable[[], None] | None = field(default=None, kw_only=True)


class ToolPluginContext:
    '''每次装配独占一组资源。由宿主创建并在失败、卸载或关闭时回收。

    例如 context = ToolPluginContext()，工厂使用 context.own(connection) 登记资源。
    '''

    def __init__(self) -> None:
        self.cancel: Event = Event()
        self._resources: ExitStack = ExitStack()
        self._cancellations: list[Callable[[], None]] = []

    def own(
        self,
        resource: _Resource,
        *,
        close: Callable[[], None] | None = None,
        request_cancel: Callable[[], None] | None = None,
    ) -> _Resource:
        '''登记并返回 resource。例如 connection = context.own(connect())。

        close 默认使用资源的 close 方法。可选 request_cancel 在释放前执行。
        两者均须同步完成。调用方应在下一步可能失败的初始化操作前登记资源。
        '''
        if close is None:
            close = getattr(resource, 'close', None)
        if not callable(close) or inspect.iscoroutinefunction(close):
            raise TypeError('Tool plugin cleanup must be synchronous')
        if request_cancel is not None and (
            not callable(request_cancel) or inspect.iscoroutinefunction(request_cancel)
        ):
            raise TypeError('Tool plugin cancellation must be synchronous')
        self._resources.callback(close)
        if request_cancel is not None:
            self._cancellations.append(request_cancel)
        return resource

    def request_cancel(self) -> None:
        '''逆序通知取消。例如 context.request_cancel() 重复调用不重复通知。'''
        if self.cancel.is_set():
            return
        self.cancel.set()
        errors: list[Exception] = []
        for callback in reversed(self._cancellations):
            try:
                callback()
            except Exception as error:
                errors.append(error)
        self._cancellations.clear()
        if errors:
            raise ExceptionGroup('TOOL_PLUGIN_CANCEL_FAILED', errors)

    def close(self) -> None:
        '''先通知取消再逆序释放资源。例如 context.close() 在取消失败时也执行清理。'''
        try:
            self.request_cancel()
        finally:
            self._resources.close()
