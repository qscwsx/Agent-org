'''在多个 Worker 回合之间分配执行名额，等待作业与审批时归还名额。'''
from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Condition, Event, Lock
from weakref import WeakValueDictionary

from . import configuration


@dataclass(eq=False)
class _Turn:
    '''一次回合的调度记录。示例：_Turn(agent_id, cancel) 从 READY 开始。'''

    agent_id: str
    cancel: Event
    state: str = 'READY'


class AgentScheduler:
    '''同一宿主的 FIFO 执行队列。示例：with scheduler.turn('报价', cancel): 执行模型步骤。'''

    def __init__(self, capacity: int) -> None:
        '''设置同时运行的 Agent 上限。示例：AgentScheduler(1)。'''
        self.capacity = capacity
        self._changed = Condition()
        self._ready: deque[_Turn] = deque()
        self._turns: dict[str, _Turn] = {}
        self._active = 0
        self._current: ContextVar[_Turn | None] = ContextVar('sandbox_turn', default=None)

    def wake(self) -> None:
        '''通知已取消但仍在等待名额的回合。示例：取消模型流后 scheduler.wake()。'''
        with self._changed:
            self._changed.notify_all()

    def state(self, agent_id: str) -> str | None:
        '''查询本调度器中的回合状态。示例：state('报价') 可返回 WAITING_APPROVAL。'''
        with self._changed:
            item = self._turns.get(agent_id)
            return item.state if item else None

    def _acquire(self, item: _Turn) -> None:
        '''在条件锁内排队并等待名额。示例：回合创建或作业等待结束时调用。'''
        item.state = 'READY'
        self._ready.append(item)
        try:
            self._changed.wait_for(lambda: item.cancel.is_set() or (
                self._ready[0] is item and self._active < self.capacity
            ))
            if not item.cancel.is_set():
                self._active += 1
                item.state = 'RUNNING'
        finally:
            self._ready.remove(item)
            self._changed.notify_all()

    @contextmanager
    def turn(self, agent_id: str, cancel: Event) -> Iterator[None]:
        '''排队获得名额，回合结束一次性归还。示例：with scheduler.turn('纪要', cancel): ...。'''
        item = _Turn(agent_id, cancel)
        with self._changed:
            if agent_id in self._turns:
                raise RuntimeError('AGENT_TURN_BUSY')
            self._turns[agent_id] = item
            self._acquire(item)
        receipt = self._current.set(item)
        try:
            yield
        finally:
            self._current.reset(receipt)
            with self._changed:
                if item.state == 'RUNNING':
                    self._active -= 1
                del self._turns[agent_id]
                self._changed.notify_all()

    @contextmanager
    def waiting(self, reason: str) -> Iterator[None]:
        '''作业或审批等待期间让出名额，唤醒后重新入队。示例：with scheduler.waiting('WAITING_TOOL'): ...。'''
        item = self._current.get()
        if item is None or item.state != 'RUNNING':
            # 宿主直接调用和入站 MCP 没有占用模型名额。
            yield
            return
        with self._changed:
            item.state = reason
            self._active -= 1
            self._changed.notify_all()
        try:
            yield
        finally:
            with self._changed:
                if not item.cancel.is_set():
                    self._acquire(item)


_schedulers: WeakValueDictionary[Path, AgentScheduler] = WeakValueDictionary()
_registry_lock = Lock()


def scheduler_for(state_directory: Path) -> AgentScheduler:
    '''复用同一宿主状态目录的调度器。示例：scheduler_for(manager.state_directory)。'''
    key = state_directory.resolve()
    with _registry_lock:
        scheduler = _schedulers.get(key)
        if scheduler is None:
            scheduler = AgentScheduler(configuration.MAX_ACTIVE_AGENTS)
            _schedulers[key] = scheduler
        return scheduler
