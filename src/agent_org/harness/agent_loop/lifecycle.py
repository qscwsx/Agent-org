"""Optional execution hooks. The loop knows no task or sandbox state."""
from contextlib import contextmanager
from functools import wraps
from typing import Protocol


class RequestDelivery(Protocol):
    def append_pending(self, history, path): ...
    def included_in_request(self): ...
    def decorate_results(self, results): ...


class AgentLifecycle:
    def __init__(self, delivery: RequestDelivery | None = None):
        self.delivery = delivery

    @contextmanager
    def scope(self, loop, prompt, output_path):
        yield output_path

    def request_allowed(self):
        return True

    def completion_text(self):
        return None

    def record_message(self, message, *, interrupted=False):
        pass

    def before_request(self, history, path, model):
        if self.delivery is not None:
            self.delivery.append_pending(history, path)
            model.on_request_sent = self.delivery.included_in_request

    def after_interruption(self, history, path):
        if self.delivery is not None:
            self.delivery.append_pending(history, path)

    def decorate_results(self, results):
        if self.delivery is not None:
            self.delivery.decorate_results(results)


def lifecycle_scope(function):
    @wraps(function)
    def run(loop, prompt, *args, **kwargs):
        with loop.lifecycle.scope(loop, prompt, kwargs.get('output_path')) as path:
            if path is not None:
                kwargs['output_path'] = path
            return function(loop, prompt, *args, **kwargs)
    return run
