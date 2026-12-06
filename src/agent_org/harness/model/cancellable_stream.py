'''使用独立异步任务将网络流转换为同步迭代器，统一超时、背压和取消。'''

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from contextvars import copy_context
from time import monotonic

from openai import AsyncOpenAI, AsyncStream
from . import stream_policy
from .. import configuration as cfg
from agent_org.harness.configuration import env_seconds


class CancellableStream:
    '''把异步模型流转成可中断的迭代器。例如遍历 CancellableStream(options, request) 后 close()。'''

    def __init__(
        self, options: dict[str, object], request: dict[str, object], *,
        client_factory: Callable[..., AsyncOpenAI] = AsyncOpenAI,
        on_request_sent: Callable[[dict[str, object]], None] | None = None,
        on_request_error: Callable[[Exception], None] | None = None,
        first_chunk_timeout: float | None = None, idle_chunk_timeout: float | None = None,
        close_timeout: float | None = None, receiver: Callable[[], AsyncIterator[object]] | None = None,
        create_stream: Callable[[AsyncOpenAI, dict[str, object]],
                                Awaitable[tuple[AsyncStream, dict[str, object]]]] | None = None,
    ) -> None:
        '''配置流式请求。例如传 receiver 可读取记录回放，省略各超时时从统一配置读取。'''
        # 总重试次数由 AgentLoop 管理，SDK 层不再叠加重试。
        self._options, self._request = {**options, 'max_retries': 0}, request
        self._on_request_sent = on_request_sent
        self._on_request_error = on_request_error
        self._client_factory = client_factory
        self._receiver = receiver
        self._create_stream = create_stream
        self._queue = Queue(maxsize=cfg.STREAM_QUEUE_CHUNKS)
        self._cancelled, self._done = Event(), Event()
        self._lock = Lock()
        self._loop = self._task = self._thread = None
        self._error = None
        self._first_timeout = env_seconds("PA_MODEL_FIRST_CHUNK_TIMEOUT_SECONDS", stream_policy.FIRST_CHUNK_TIMEOUT) if first_chunk_timeout is None else first_chunk_timeout
        self._idle_timeout = env_seconds("PA_MODEL_IDLE_CHUNK_TIMEOUT_SECONDS", stream_policy.IDLE_CHUNK_TIMEOUT) if idle_chunk_timeout is None else idle_chunk_timeout
        self._close_timeout = env_seconds("PA_MODEL_STREAM_CLOSE_TIMEOUT_SECONDS", stream_policy.STREAM_CLOSE_TIMEOUT) if close_timeout is None else close_timeout
        if min(self._first_timeout, self._idle_timeout, self._close_timeout) <= 0:
            raise ValueError('Stream timeouts must be positive')
        self._remaining = self._first_timeout
        self._received = self._finished = False

    def __iter__(self):
        return self

    def __next__(self) -> object:
        '''返回一段模型流或在取消后结束。例如 next(stream)。'''
        # Count time spent waiting for HTTP, not time the caller spends logging,
        # rendering or executing tools. Empty chunks do not reset this budget.
        started = monotonic()
        with self._lock:
            if self._thread is None and not self._cancelled.is_set():
                self._thread = Thread(target=copy_context().run, args=(self._worker,), name="model-stream")
                self._thread.start()
        while not self._cancelled.is_set():
            try:
                interval = min(cfg.STREAM_CANCEL_CHECK_SECONDS, max(0, self._remaining))
                chunk = self._queue.get(timeout=interval)
            except Empty:
                if self._done.is_set():
                    if self._error is not None:
                        raise self._error
                    break
                chunk = None
            elapsed = monotonic() - started
            self._remaining -= elapsed
            started = monotonic()
            if self._cancelled.is_set():
                break
            if chunk is not None:
                useful, finished = stream_policy.stream_progress(chunk)
                self._finished = self._finished or finished
                if useful:
                    self._received = True
                    self._remaining = self._idle_timeout
                    return chunk
            if self._remaining <= 0:
                self.cancel()
                # A terminal frame already ended generation. A missing usage/
                # DONE trailer must never cause the completed response to replay.
                if self._finished:
                    break
                raise stream_policy.StreamIdleTimeout(
                    'idle' if self._received else 'first_chunk',
                    self._idle_timeout if self._received else self._first_timeout)
            if chunk is not None:
                return chunk
        raise StopIteration

    async def _receive(self):
        with self._lock:
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.current_task()
        if self._cancelled.is_set():
            return
        if self._receiver is not None:
            async for chunk in self._receiver():
                await self._enqueue(chunk)
            return
        async with self._client_factory(**self._options) as client:
            if self._create_stream is None:
                stream = await client.chat.completions.create(**self._request)
            else:
                stream, self._request = await self._create_stream(client, self._request)
            async with stream:
                if self._on_request_sent is not None:
                    await asyncio.to_thread(self._on_request_sent, self._request)
                async for chunk in stream:
                    await self._enqueue(chunk)

    async def _enqueue(self, chunk: object) -> None:
        '''复用有界队列与取消机制；示例：await stream._enqueue(normalized_chunk)。'''
        while True:
            try:
                self._queue.put_nowait(chunk)
                break
            except Full:
                await asyncio.sleep(cfg.STREAM_BACKPRESSURE_RETRY_SECONDS)

    def _worker(self):
        try:
            asyncio.run(self._receive())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._error = exc
            if self._on_request_error is not None:
                try:
                    self._on_request_error(exc)
                except Exception as logging_error:
                    self._error = logging_error
        finally:
            with self._lock:
                self._loop = self._task = None
            self._done.set()

    def cancel(self):
        with self._lock:
            if self._cancelled.is_set():
                return
            self._cancelled.set()
            if self._loop is not None and not self._loop.is_closed():
                try:
                    self._loop.call_soon_threadsafe(self._task.cancel)
                except RuntimeError:
                    # The worker can finish and close its loop concurrently.
                    if not self._loop.is_closed():
                        raise

    def close(self):
        self.cancel()
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout=self._close_timeout)
            if thread.is_alive():
                raise stream_policy.StreamCleanupError('Previous model HTTP worker has not exited')
