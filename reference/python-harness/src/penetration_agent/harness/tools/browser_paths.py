"""Project browser screenshot references into the model's virtual namespace.

These are broker-resolved references, not filesystem mounts. Private context
storage remains on the host and is never made accessible to sandbox commands.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import re
from typing import Any


SCREENSHOT_PREFIX = "/workspace/evidence/screenshots/"


def _filename(reference: str) -> str:
    if not reference.startswith(SCREENSHOT_PREFIX):
        raise ValueError("Expected a virtual screenshot path")
    name = reference[len(SCREENSHOT_PREFIX):]
    if (not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:png|jpg|jpeg)", name, re.IGNORECASE)
            or ".." in name):
        raise ValueError("Invalid virtual screenshot filename")
    return name


def resolve_screenshot_reference(reference: str, directory: str | Path) -> Path:
    """Resolve only a canonical screenshot reference within trusted run storage."""
    name = _filename(reference)
    root = Path(directory).resolve()
    path = (root / name).resolve()
    if path.parent != root:
        raise ValueError("Screenshot reference leaves its storage directory")
    return path


def screenshot_reference(path: str, directory: str | Path | None) -> str:
    """Convert host output (or validate an existing virtual reference)."""
    if path.startswith(SCREENSHOT_PREFIX):
        _filename(path)
        return path
    if directory is None:
        raise ValueError("Screenshot storage is not bound")
    root = Path(directory).resolve()
    candidate = Path(path)
    if not candidate.is_absolute() or candidate.resolve().parent != root:
        raise ValueError("Screenshot path is outside run storage")
    reference = SCREENSHOT_PREFIX + candidate.name
    _filename(reference)
    return reference


def public_browser_result(
    operation: str, result: dict[str, Any], directory: str | Path | None,
    *, browser_directory: str | Path | None = None,
) -> dict[str, Any]:
    """Remove private storage paths before a browser result reaches history."""
    public = deepcopy(result)
    if public.get("success") is False:
        error = public.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
            code = "BROWSER_ACTION_FAILED"
        # Native exception messages can contain paths outside the known roots.
        return {"success": False, "error": {"code": code,
                "message": "Browser operation failed; host diagnostics are not exposed."}}

    def rewrite_artifact(artifact: Any) -> None:
        if isinstance(artifact, dict) and "path" in artifact:
            if not isinstance(artifact["path"], str):
                raise ValueError("Invalid screenshot path")
            artifact["path"] = screenshot_reference(artifact["path"], directory)

    try:
        data = public.get("data")
        if operation == "browser_screenshot":
            rewrite_artifact(data)
        elif operation == "browser_observe" and isinstance(data, dict):
            rewrite_artifact(data.get("screenshot"))
        evidence = public.get("evidence")
        if isinstance(evidence, list):
            for artifact in evidence:
                if isinstance(artifact, dict) and artifact.get("type") == "screenshot":
                    rewrite_artifact(artifact)
    except (OSError, ValueError, RuntimeError):
        return {"success": False, "error": {"code": "SCREENSHOT_PATH_INVALID",
                "message": "Screenshot is outside the current run or has an invalid reference."}}

    # Also hide known storage prefixes in browser metadata and diagnostic text.
    mappings: list[tuple[str, str]] = []
    if directory is not None:
        root = Path(directory).resolve()
        mappings.extend([(str(root), SCREENSHOT_PREFIX.rstrip("/")),
                         (str(root.parent), "/virtual/browser-context")])
    if browser_directory is not None and operation in ("browser_capabilities", "browser_setup"):
        mappings.append((str(Path(browser_directory).resolve()), "/virtual/browser"))

    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, str):
            for host, virtual in sorted(mappings, key=lambda pair: len(pair[0]), reverse=True):
                for spelling in {host, host.replace("\\", "/"), host.replace("\\", "\\\\")}:
                    value = re.sub(re.escape(spelling), lambda match: virtual, value, flags=re.IGNORECASE)
            if value.startswith(("/virtual/", "/workspace/evidence/")):
                value = value.replace("\\", "/")
            return value
        return value

    return clean(public)
