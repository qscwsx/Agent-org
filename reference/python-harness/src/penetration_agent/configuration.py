"""Typed, late-bound operator budgets from the process environment.

The web entry point loads project/.env before constructing services. Reading at
construction/call time avoids freezing defaults before dotenv is loaded. Explicit
constructor arguments still win over these defaults. Errors never echo values.
"""
import math
import os


def _value(name, alias=None):
    value = os.getenv(name)
    if value is None and alias:
        value = os.getenv(alias)
    return value.strip() if value is not None else None


def env_int(name, default, *, minimum=1, maximum=None, alias=None):
    raw = _value(name, alias)
    try:
        value = default if raw in (None, '') else int(raw)
        if type(value) is not int or value < minimum or maximum is not None and value > maximum:
            raise ValueError()
        return value
    except (ValueError, TypeError) as exc:
        raise ValueError(f'{name} must be an integer >= {minimum}'
                         + (f' and <= {maximum}' if maximum is not None else '')) from exc


def env_optional_int(name, default=None, *, minimum=1):
    raw = _value(name)
    if raw == '' or raw is None and default is None:
        return None
    return env_int(name, default, minimum=minimum)


def env_seconds(name, default, *, maximum=None, alias=None, allow_zero=False):
    raw = _value(name, alias)
    try:
        value = float(default if raw in (None, '') else raw)
        if (not math.isfinite(value) or value < 0 or not allow_zero and value == 0
                or maximum is not None and value > maximum):
            raise ValueError()
        return value
    except (ValueError, TypeError) as exc:
        raise ValueError(f'{name} must be finite seconds {">=" if allow_zero else ">"} 0'
                         + (f' and <= {maximum}' if maximum is not None else '')) from exc


def env_delays(name, default):
    raw = _value(name)
    try:
        result = tuple(default) if raw in (None, '') else tuple(float(part.strip()) for part in raw.split(','))
        if not result or any(not math.isfinite(value) or value < 0 for value in result):
            raise ValueError()
        return result
    except (ValueError, TypeError) as exc:
        raise ValueError(f'{name} must be comma-separated finite seconds >= 0') from exc


def env_optional_seconds(name):
    if _value(name) in (None, ''):
        return None
    return env_seconds(name, 0, allow_zero=True)
