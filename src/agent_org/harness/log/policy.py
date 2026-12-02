"""One live, host-owned diagnostic policy shared by existing logger instances."""
from threading import RLock

LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


def validate_level(value):
    if not isinstance(value, str) or value not in LEVELS:
        raise ValueError("日志等级必须为 DEBUG、INFO、WARNING、ERROR 或 CRITICAL")
    return value


class DiagnosticPolicy:
    def __init__(self, minimum="WARNING"):
        self.lock = RLock()
        self.minimum = validate_level(minimum)

    def configure(self, minimum):
        with self.lock:
            self.minimum = validate_level(minimum)

    def allows(self, level):
        return LEVELS[validate_level(level)] >= LEVELS[self.minimum]


diagnostic_policy = DiagnosticPolicy()
