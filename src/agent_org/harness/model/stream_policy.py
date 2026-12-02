"""Shared request deadlines and bounded stream recovery errors."""

from ..configuration import (
    FIRST_CHUNK_TIMEOUT, IDLE_CHUNK_TIMEOUT, MODEL_MAX_RETRIES,
    STREAM_CLOSE_TIMEOUT, STREAM_RETRY_DELAYS,
)

MAX_STREAM_ATTEMPTS = 1 + MODEL_MAX_RETRIES


class StreamIdleTimeout(TimeoutError):
    def __init__(self, phase, seconds):
        self.phase, self.seconds = phase, seconds
        super().__init__(f"Model stream {phase} timeout after {seconds:g}s")


class StreamRetriesExhausted(RuntimeError):
    """The host must pause instead of resetting the retry budget in a new turn."""


class IncompleteModelResponse(RuntimeError):
    def __init__(self, finish_reason):
        self.finish_reason = finish_reason
        super().__init__(
            f"Model response incomplete or inconsistent: finish_reason={finish_reason!r}")


class StreamCleanupError(RuntimeError):
    """The old HTTP worker is still alive; starting another request is unsafe."""


def stream_progress(chunk):
    """Ignore empty/role-only chunks, but count reasoning and tool fragments."""
    choices = getattr(chunk, 'choices', None) or []
    if not choices:
        return False, False
    choice = choices[0]
    finished = getattr(choice, 'finish_reason', None) is not None
    delta = getattr(choice, 'delta', None)
    useful = bool(getattr(delta, 'content', None) or getattr(delta, 'reasoning_content', None))
    for call in getattr(delta, 'tool_calls', None) or []:
        function = getattr(call, 'function', None)
        useful = useful or bool(getattr(call, 'id', None) or getattr(function, 'name', None)
                                or getattr(function, 'arguments', None))
    return useful or finished, finished
