'''保存宿主向当前 Worker 公布的任务就绪状态，并在通知、取消或超时时唤醒等待。'''

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Condition, Event
from typing import Literal


WaitStatus = Literal["ready", "completed", "timed_out", "cancelled", "unknown_task"]
_turn_cancel: ContextVar[Event | None] = ContextVar("tool_turn_cancel", default=None)


@contextmanager
def tool_turn(cancel: Event) -> Iterator[None]:
    '''绑定本批调用的取消信号。示例：with tool_turn(cancel): adapter.execute_tool_calls(calls)。'''
    token = _turn_cancel.set(cancel)
    try:
        yield
    finally:
        _turn_cancel.reset(token)


class TaskWaits:
    '''会话内任务信号。示例：waits = TaskWaits(closed); waits.publish("quote-1", ready=True)。'''

    def __init__(self, closed: Event) -> None:
        '''使用适配器的关闭信号初始化。示例：TaskWaits(Event())。'''
        self._closed: Event = closed
        self._condition: Condition = Condition()
        self._tasks: dict[str, bool] = {}
        self._interrupt_count: int = 0

    def publish(self, task_id: str, *, ready: bool) -> None:
        '''公布授权任务或更新就绪状态，供等待及恢复使用。示例：waits.publish("quote-1", ready=False)。'''
        if not isinstance(task_id, str) or not task_id.strip() or type(ready) is not bool:
            raise ValueError("INVALID_TASK_SIGNAL")
        with self._condition:
            self._tasks[task_id] = ready
            self._condition.notify_all()

    def interrupt(self) -> None:
        '''唤醒当前所有等待，保留任务状态供下一轮使用。示例：adapter.interrupt_calls()。'''
        with self._condition:
            self._interrupt_count += 1
            self._condition.notify_all()

    def wait(self, task_id: str | None, seconds: float) -> WaitStatus:
        '''在同一把锁下检查状态并订阅通知。示例：waits.wait("quote-1", 0) 查询一次。'''
        turn = _turn_cancel.get()
        with self._condition:
            generation = self._interrupt_count

            def cancelled() -> bool:
                '''检查等待期间的中断及入场前的回合取消。示例：cancelled() 为真时立即返回。'''
                return (self._closed.is_set() or generation != self._interrupt_count
                        or (turn is not None and turn.is_set()))

            if task_id is not None and task_id not in self._tasks:
                return "unknown_task"
            self._condition.wait_for(
                lambda: cancelled() or (task_id is not None and self._tasks[task_id]), seconds,
            )
            if cancelled():
                return "cancelled"
            if task_id is None:
                return "completed"
            return "ready" if self._tasks[task_id] else "timed_out"
