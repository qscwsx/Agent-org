'''管理可选的请求投递回调和宿主提供的回合执行作用域。'''
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from functools import wraps
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING, Protocol, cast

from ..context.history import MessageHistory
from ..context.messages import AssistantMessage, ToolMessage, UserMessage

if TYPE_CHECKING:
    from .loop import AgentLoop
    from ..sandbox_tools import SandboxTools
    from ..model.base import ModelAdapter

class RequestDelivery(Protocol):
    '''已有插件的可选投递契约。例如 AgentLifecycle(delivery) 转发真实请求回执。'''

    def append_pending(self, history: MessageHistory, path: Path) -> None:
        '''将待投递内容加入请求历史。例如在 before_request 时调用。'''
        ...

    def included_in_request(self, receipt: Mapping[str, object]) -> None:
        '''确认请求中的实际消息。例如 SDK 响应建立后调用。'''
        ...

    def decorate_results(self, results: Sequence[ToolMessage]) -> None:
        '''在历史结算前处理原工具结果。例如 decorate_results([result])。'''
        ...


class AgentLifecycle:
    '''为 Agent 循环提供可组合的宿主钩子。例如 AgentLifecycle(delivery).before_request(...)。'''

    def __init__(self, delivery: RequestDelivery | None = None) -> None:
        '''设置可选的请求投递实现。例如 AgentLifecycle() 使用默认生命周期。'''
        self.delivery = delivery

    @contextmanager
    def scope(
        self, loop: AgentLoop, prompt: str | UserMessage, output_path: str | Path | None,
    ) -> Iterator[str | Path | None]:
        '''允许宿主指定这次循环的记录位置。例如 with lifecycle.scope(loop, prompt, path)。'''
        yield output_path

    def request_allowed(self) -> bool:
        '''确认当前步骤仍可请求模型。例如循环发起流请求前调用。'''
        return True

    def completion_text(self) -> str | None:
        '''返回宿主提前结算的文本。例如普通会话返回 None。'''
        return None

    def record_message(self, message: AssistantMessage, *, interrupted: bool = False) -> None:
        '''可选的助手消息观察点。例如宿主接收已停止的输出时使用 interrupted=True。'''
        pass

    def before_request(self, history: MessageHistory, path: Path, model: ModelAdapter) -> None:
        '''绑定一轮的待投递内容及回执。例如模型准备请求前调用。'''
        if self.delivery is not None:
            self.delivery.append_pending(history, path)
            model.on_request_sent = self.delivery.included_in_request

    def after_interruption(self, history: MessageHistory, path: Path) -> None:
        '''允许原有服务整理中断后的历史。例如模型流已退出时调用。'''
        if self.delivery is not None:
            self.delivery.append_pending(history, path)

    def decorate_results(self, results: Sequence[ToolMessage]) -> None:
        '''向已有服务转交完整批次。例如工具结果进入历史前调用。'''
        if self.delivery is not None:
            self.delivery.decorate_results(results)

    def after_tool_batch(self, results: Sequence[ToolMessage]) -> None:
        """整批结果配对后、写入历史前执行，例如接入方可复用 decorate_results(results)。"""
        self.decorate_results(results)


@contextmanager
def _sandbox_turn(sandbox: SandboxTools, loop: AgentLoop) -> Iterator[None]:
    """在上层处理沙箱的中断信号，确保阻塞中的模型流和远端请求也能被唤醒。"""
    wake = Event()
    finished = Event()

    def interrupt() -> None:
        wake.wait()
        if not finished.is_set():
            loop.request_cancel()

    with sandbox.turn(loop.cancel_event, wake):
        # 仅沙箱回合需要这个等待者。正常退出和异常退出都要收回，防止影响下一回合。
        listener = Thread(target=interrupt, name='sandbox-interrupt')
        listener.start()
        try:
            yield
        finally:
            finished.set()
            wake.set()
            listener.join()


def lifecycle_scope(function: Callable[..., AssistantMessage]) -> Callable[..., AssistantMessage]:
    '''为循环方法接入可选沙箱名额与控制边界。例如 @lifecycle_scope 修饰 AgentLoop.run。'''
    @wraps(function)
    def run(
        loop: AgentLoop, prompt: str | UserMessage, *args: object, **kwargs: object,
    ) -> AssistantMessage:
        '''进入宿主作用域，在退出时归还名额。例如 loop.run('继续', output_path=path)。'''
        sandbox = getattr(loop.tool_state, 'sandbox_tools', None)
        turn = _sandbox_turn(sandbox, loop) if sandbox is not None else nullcontext()
        output_path = cast(str | Path | None, kwargs.get('output_path'))
        with ExitStack() as stack:
            state = loop.tool_state
            if loop.managed_run is None:
                stack.enter_context(state.turn(loop.request_cancel))
            elif loop.managed_run != state.run_id:
                raise RuntimeError('WORKER_TURN_UNAVAILABLE')
            stack.enter_context(turn)
            path = stack.enter_context(loop.lifecycle.scope(loop, prompt, output_path))
            if path is not None:
                kwargs['output_path'] = path
            # 生命周期钩子可能选择其他路径，必须核对实际写入的记录。
            effective_path = path if path is not None else output_path
            if effective_path is not None:
                state.bind_history(Path(effective_path))
            return function(loop, prompt, *args, **kwargs)
    return run
