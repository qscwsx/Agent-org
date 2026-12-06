'''记录宿主私有诊断日志，按统一预算控制单条记录和日志轮转。'''

from contextlib import contextmanager
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from dataclasses import asdict, is_dataclass
from functools import wraps
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from threading import RLock
from time import monotonic
import traceback
from uuid import uuid4
from .policy import DiagnosticPolicy, diagnostic_policy, validate_level
from .. import configuration as cfg


_current = ContextVar("diagnostic_logger", default=None)
_correlation = ContextVar("diagnostic_correlation", default={})
_secret_key = re.compile(r"(?:api[_-]?key|authorization|password|passwd|secret|access[_-]?token|refresh[_-]?token|cookie|x-workspace-token|^token$|^owner$)", re.I)
_assignment = re.compile(r'''((?:api[_-]?key|authorization|password|passwd|secret|access[_-]?token|refresh[_-]?token|token|cookie)\s*["']?\s*[:=]\s*["']?)([^\s&"',;}]+)''', re.I)
_bearer = re.compile(r"\b(Bearer|Basic)\s+[^\s\"',;}]+", re.I)
_url_credentials = re.compile(r"(https?://)[^/@\s]+:[^/@\s]+@", re.I)
_query_credentials = re.compile(r"([?&](?:key|api_key|access_token|token)=)[^&\s\"']+", re.I)
_registered_secrets = set()
_secrets_lock = RLock()


class LogWriteError(RuntimeError):
    """A diagnostic record could not be persisted; callers must expose this failure."""


def register_secret(value):
    if isinstance(value, str) and len(value) >= 4:
        with _secrets_lock:
            _registered_secrets.add(value)


def redact(value):
    if is_dataclass(value) and not isinstance(value, type):
        return redact(asdict(value))
    if isinstance(value, dict):
        return {str(key): "[REDACTED]" if _secret_key.search(str(key)) else redact(item)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        with _secrets_lock:
            secrets = _registered_secrets | {v for k, v in os.environ.items()
                                            if _secret_key.search(k) and len(v) >= 4}
        for secret in sorted(secrets, key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
        value = _bearer.sub(r"\1 [REDACTED]", value)
        value = _assignment.sub(r"\1[REDACTED]", value)
        value = _query_credentials.sub(r"\1[REDACTED]", value)
        return _url_credentials.sub(r"\1[REDACTED]@", value)
    if isinstance(value, float) and not math.isfinite(value):
        return {"non_finite_number": str(value)}
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, bytes):
        return redact(value.decode("utf-8", errors="replace"))
    return redact(str(value))


def current_logger():
    return _current.get()


@contextmanager
def bind_logger(logger, *, reset_correlation=False, **correlation):
    token = _current.set(logger)
    link = _correlation.set(correlation if reset_correlation else {**_correlation.get(), **correlation})
    try:
        yield
    finally:
        _correlation.reset(link)
        _current.reset(token)


def exception_details(exc):
    # Do not capture locals or HTTP request/response objects containing credentials.
    return {"type": type(exc).__name__, "message": str(exc),
            "traceback": "".join(traceback.TracebackException.from_exception(exc, capture_locals=False).format(chain=True))}


def result_failed(value):
    if hasattr(value, "tool_call_id"):
        value = value.content
    if isinstance(value, dict) and value.get("status") == "cancelled":
        return False
    return isinstance(value, dict) and (value.get("success") is False or value.get("ok") is False or bool(value.get("error"))
        or value.get("status") in ("failed", "timed_out", "interrupted", "output_limited")
        or value.get("timed_out") is True
        or (isinstance(value.get("exit_code"), int) and value["exit_code"] != 0))


def brief(value: object, depth: int = 0) -> object:
    '''生成有限大小的诊断副本。例如 brief(result) 仅截取供定位故障使用的字段。'''
    if isinstance(value, str):
        if value.startswith('data:'):
            return {"omitted": "binary", "characters": len(value)}
        value = redact(value)
        if len(value) <= cfg.LOG_PREVIEW_CHARS:
            return value
        return {"preview": value[:cfg.LOG_PREVIEW_CHARS], "characters": len(value), "truncated": True}
    if isinstance(value, bytes):
        return {"bytes": len(value)}
    if depth >= cfg.LOG_PREVIEW_DEPTH:
        return {"omitted_type": type(value).__name__}
    if is_dataclass(value) and not isinstance(value, type):
        from dataclasses import fields
        return brief({field.name: getattr(value, field.name) for field in fields(value)}, depth)
    if isinstance(value, dict):
        from itertools import islice
        result = {str(key): '[REDACTED]' if _secret_key.search(str(key)) else brief(item, depth + 1)
                  for key, item in islice(value.items(), cfg.LOG_PREVIEW_FIELDS)}
        if len(value) > len(result):
            result['_omitted_fields'] = len(value) - len(result)
        return result
    if isinstance(value, (list, tuple)):
        if len(value) <= cfg.LOG_PREVIEW_ITEMS:
            return [brief(item, depth + 1) for item in value]
        return {"count": len(value), "sample": [
            brief(item, depth + 1) for item in value[:cfg.LOG_PREVIEW_ITEMS]
        ]}
    return value


class JsonlLogger:
    '''将一次运行的诊断保存在受管日志中。例如 JsonlLogger(path, run_id=rid).emit(...)。'''

    def __init__(
        self, path: str | Path, *, run_id: str | None = None, workspace_id: str | None = None,
        project_id: str | None = None, policy: DiagnosticPolicy | None = None,
        max_bytes: int = cfg.LOG_ROTATION_BYTES, backups: int = cfg.LOG_BACKUP_COUNT,
    ) -> None:
        '''检查已有日志的归属和顺序。例如 JsonlLogger(path, run_id='演示')。'''
        self.path = Path(path)
        self.identity = dict(run_id=run_id, workspace_id=workspace_id, project_id=project_id)
        self.lock = RLock()
        self.sequence = 0
        self.failed = False
        self.policy = policy or diagnostic_policy
        if (type(max_bytes) is not int or max_bytes < cfg.LOG_MIN_ROTATION_BYTES
                or type(backups) is not int or not 1 <= backups <= cfg.LOG_MAX_BACKUP_COUNT):
            raise ValueError("Invalid diagnostic rotation limits")
        self.max_bytes, self.backups = max_bytes, backups
        try:
            self._check_parents()
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._check_parents()
            if self.path.exists() or self.path.is_symlink():
                self._check_file()
                with self.path.open(encoding="utf-8") as stream:
                    for line in stream:
                        row = json.loads(line)
                        if (type(row.get("seq")) is not int or row["seq"] < 1
                                or (self.sequence and row["seq"] != self.sequence + 1)
                                or row.get("run_id") != run_id):
                            raise ValueError("Journal identity or sequence mismatch")
                        self.sequence = row["seq"]
                        if not line.endswith("\n"):
                            raise ValueError("Incomplete journal tail")
            else:
                previous = self.path.with_name(self.path.name + '.1')
                if previous.exists():
                    self._check_file(previous)
                    with previous.open(encoding='utf-8') as stream:
                        for line in stream:
                            row = json.loads(line)
                            if row.get('run_id') != run_id or not line.endswith('\n'):
                                raise ValueError('Invalid rotated journal')
                            self.sequence = row['seq']
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
            self._check_file()
            previous = self.path.with_name(self.path.name + '.1')
            if not self.sequence and previous.exists():
                self._check_file(previous)
                with previous.open(encoding='utf-8') as stream:
                    for line in stream:
                        row = json.loads(line)
                        if (type(row.get('seq')) is not int or row['seq'] < 1 or
                                self.sequence and row['seq'] != self.sequence + 1 or
                                row.get('run_id') != run_id or not line.endswith('\n')):
                            raise ValueError('Invalid rotated journal')
                        self.sequence = row['seq']
        except Exception as exc:
            self._fail(exc)

    def _check_parents(self):
        for path in [*reversed(self.path.parent.parents), self.path.parent]:
            if path.exists() or path.is_symlink():
                info = path.lstat()
                if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValueError("Log directory contains a link or non-directory")

    def _check_file(self, path=None):
        info = (path or self.path).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Log must be a regular unlinked file")
        return info

    def enabled(self, level="INFO"):
        return self.policy.allows(level)

    def _rotate(self):
        for index in range(self.backups, 0, -1):
            source = self.path if index == 1 else self.path.with_name(self.path.name + f'.{index - 1}')
            destination = self.path.with_name(self.path.name + f'.{index}')
            if destination.exists() or destination.is_symlink():
                self._check_file(destination)
            if source.exists() or source.is_symlink():
                self._check_file(source)
                os.replace(source, destination)
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)

    def _fail(self, exc):
        self.failed = True
        # This is a last-resort visible diagnostic, not a claim the journal succeeded.
        print(json.dumps(redact({"event": "logging.write_failed", "path": str(self.path),
                                 "exception": exception_details(exc)}), ensure_ascii=False), file=sys.stderr, flush=True)
        raise LogWriteError("运行日志写入失败，已停止继续执行；请检查磁盘、权限或日志文件完整性。") from exc

    def emit(
        self, event: str, *, component: str, reason: str, level: str = "INFO",
        exception: BaseException | None = None, data_factory: Callable[[], dict[str, object]] | None = None,
        **data: object,
    ) -> str:
        '''记录已观测的事件，按配置裁剪。示例：emit('run.closed',component='host',reason='进程组已退出')。'''
        validate_level(level)
        if not self.enabled(level):
            return "filtered"
        with self.lock:
            if self.failed:
                raise LogWriteError("运行日志当前不可写，请检查磁盘、权限或日志文件完整性。")
            if data_factory is not None:
                data.update(data_factory())
            record = {"schema_version": 1, "time": datetime.now(timezone.utc).isoformat(),
                      "seq": self.sequence + 1, **self.identity, **_correlation.get(),
                      "level": level, "component": component, "event": event, "reason": reason,
                      "evidence": brief(data)}
            if exception is not None:
                details = exception_details(exception)
                details['message'] = details['message'][:cfg.LOG_EXCEPTION_CHARS]
                details['traceback'] = details['traceback'][-cfg.LOG_TRACEBACK_CHARS:]
                record["exception"] = details
            try:
                raw = (json.dumps(redact(record), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
                if len(raw) > cfg.LOG_RECORD_BYTES:
                    record['evidence'] = {'omitted': 'diagnostic_size_limit', 'serialized_bytes': len(raw)}
                    record['reason'] = record['reason'][:cfg.LOG_REASON_CHARS]
                    raw = (json.dumps(redact(record), ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
                self._check_parents()
                before = self._check_file()
                if before.st_size and before.st_size + len(raw) > self.max_bytes:
                    self._rotate()
                    before = self._check_file()
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
                with os.fdopen(fd, "wb", buffering=0) as stream:
                    opened = os.fstat(stream.fileno())
                    if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino) or opened.st_nlink != 1:
                        raise ValueError("Log replaced during append")
                    if stream.write(raw) != len(raw):
                        raise OSError("Incomplete journal write")
                    if level in {"CRITICAL", "ERROR", "WARNING"} or event.startswith("run."):
                        os.fsync(stream.fileno())
                self.sequence += 1
                return "recorded"
            except Exception as exc:
                self._fail(exc)


def record(event, *, component, reason, level="INFO", exception=None, logger=None, data_factory=None, **data):
    target = logger if logger is not None else current_logger()
    if target is not None:
        return target.emit(event, component=component, reason=reason, level=level, exception=exception,
                           data_factory=data_factory, **data)


def observed(component, event):
    """Record actual call outcome; a structured failure is never logged as success."""
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            logger = current_logger()
            if logger is None:
                return function(*args, **kwargs)
            operation_id = uuid4().hex
            started = monotonic()
            with bind_logger(logger, operation_id=operation_id):
                record(event + ".started", component=component, level="DEBUG", reason="调用已开始", function=function.__qualname__)
                try:
                    result = function(*args, **kwargs)
                except LogWriteError:
                    raise
                except Exception as exc:
                    record(event + ".failed", component=component, level="ERROR", reason="调用抛出异常；详见原始异常及调用栈",
                           exception=exc, duration_ms=round((monotonic() - started) * 1000, 2))
                    raise
                failed = result_failed(result)
                record(event + (".failed" if failed else ".finished"), component=component,
                       level="ERROR" if failed else "DEBUG",
                       reason="返回值报告失败；错误码、退出码和输出见 evidence，未推断根因" if failed else "调用正常返回",
                       result_type=type(result).__name__, failed=failed,
                       data_factory=(lambda: {'result': brief(result)}) if failed else None,
                       duration_ms=round((monotonic() - started) * 1000, 2))
                return result
        return wrapped
    return decorate
