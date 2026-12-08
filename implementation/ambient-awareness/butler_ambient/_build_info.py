"""Build-commit provenance captured once at process startup.

Reads ``_release.json`` sitting alongside this module when imported so a
long-running daemon reports the Git commit that was installed when *that*
process started rather than a file overwritten later on disk.
"""
from __future__ import annotations

import json
from pathlib import Path

_RELEASE_FILE = Path(__file__).resolve().with_name("_release.json")
_KEYS = ("commit", "built_at", "version")


def _clean(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def _read_release_file(path: Path | None = None) -> dict[str, str | None]:
    target = _RELEASE_FILE if path is None else Path(path)
    info: dict[str, str | None] = {key: None for key in _KEYS}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return info
    if not isinstance(raw, dict):
        return info
    for key in _KEYS:
        info[key] = _clean(raw.get(key))
    return info


_STARTUP_INFO: dict[str, str | None] = _read_release_file()


def reload_build_info(path: Path | None = None) -> dict[str, str | None]:
    """Re-read ``_release.json`` and refresh the cached startup snapshot (for tests)."""
    global _STARTUP_INFO
    _STARTUP_INFO = _read_release_file(path)
    return dict(_STARTUP_INFO)


def build_info() -> dict[str, str | None]:
    """Return a copy of the build provenance captured at process startup."""
    return dict(_STARTUP_INFO)


def build_commit() -> str | None:
    """Return the installed Git commit SHA captured at process startup, or ``None``."""
    return _STARTUP_INFO["commit"]
