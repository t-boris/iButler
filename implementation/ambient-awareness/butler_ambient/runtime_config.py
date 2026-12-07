"""Shared runtime environment configuration reader for ambient-awareness (BUG-043).

Reads ``~/.local/share/butler-core/runtime.json`` (overridable via ``BUTLER_RUNTIME_CONFIG``)
written by ``butler-core/deploy.py`` so ambient-awareness has no hard-coded Node version,
home directory, or owner Telegram id.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Mapping

SCHEMA = 1
_TELEGRAM_ID_RE = re.compile(r"-?[0-9]{5,20}")
_NVM_V22_RE = re.compile(r"^v22\.(\d+)(?:\.(\d+))?$")
_MAX_RUNTIME_BYTES = 65536
_MAX_OPENCLAW_BYTES = 2 * 1024 * 1024


def home_dir(env: Mapping[str, str] | None = None) -> Path:
    if env is not None:
        raw = env.get("HOME", "").strip()
        if raw:
            return Path(raw).expanduser()
    return Path.home()


def config_path(*, home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    override = source.get("BUTLER_RUNTIME_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    base = Path(home).expanduser() if home is not None else home_dir(env)
    return base / ".local/share/butler-core/runtime.json"


def load_config(path: Path | None = None, *, home: Path | None = None,
                env: Mapping[str, str] | None = None) -> dict:
    target = Path(path).expanduser() if path is not None else config_path(home=home, env=env)
    try:
        if target.is_symlink() or not target.is_file() or target.stat().st_size > _MAX_RUNTIME_BYTES:
            return {}
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    schema = data.get("schema")
    if schema is not None and schema != SCHEMA:
        return {}
    return data


def _normalize_node_bin(raw: str | Path | None, *, home: Path | None = None) -> Path | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.startswith("~/") and home is not None:
        path = home / text[2:]
    elif text == "~" and home is not None:
        path = home
    else:
        path = Path(text).expanduser()
    if path.name == "node" or path.is_file():
        return path.parent
    return path


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def node_bin_dir(*, home: Path | None = None, config: Path | None = None,
                 env: Mapping[str, str] | None = None) -> Path | None:
    source = os.environ if env is None else env
    base = Path(home).expanduser() if home is not None else home_dir(env)

    override = _normalize_node_bin(source.get("BUTLER_NODE_BIN"), home=base)
    if override is not None:
        return override

    configured = _normalize_node_bin(load_config(config, home=base, env=source).get("node_bin"), home=base)
    if configured is not None:
        return configured

    root = base / ".nvm/versions/node"
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    found: list[tuple[tuple[int, int], Path]] = []
    for entry in entries:
        match = _NVM_V22_RE.fullmatch(entry.name)
        if match and _is_executable(entry / "bin/node"):
            found.append(((int(match.group(1)), int(match.group(2) or 0)), entry / "bin"))
    if found:
        found.sort(key=lambda item: item[0], reverse=True)
        return found[0][1]

    for candidate in (base / ".openclaw/tools/node/bin", base / ".nvm/current/bin"):
        if _is_executable(candidate / "node"):
            return candidate

    which_path = source.get("PATH")
    located = shutil.which("node", path=which_path) if which_path is not None else shutil.which("node")
    if located:
        return Path(located).parent

    for candidate in (Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if _is_executable(candidate / "node"):
            return candidate
    return None


def node_executable(*, home: Path | None = None, config: Path | None = None,
                    env: Mapping[str, str] | None = None) -> Path | None:
    bin_dir = node_bin_dir(home=home, config=config, env=env)
    return (bin_dir / "node") if bin_dir is not None else None


def _parse_telegram_id(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if text.startswith("telegram:"):
        text = text.removeprefix("telegram:").strip()
    return text if _TELEGRAM_ID_RE.fullmatch(text) else None


def owner_telegram_id(*, home: Path | None = None, config: Path | None = None,
                      env: Mapping[str, str] | None = None, openclaw: Path | None = None) -> str | None:
    source = os.environ if env is None else env
    base = Path(home).expanduser() if home is not None else home_dir(env)

    override = _parse_telegram_id(source.get("BUTLER_OWNER_TELEGRAM_ID"))
    if override is not None:
        return override

    configured = _parse_telegram_id(load_config(config, home=base, env=source).get("owner_telegram_id"))
    if configured is not None:
        return configured

    openclaw_path = Path(openclaw).expanduser() if openclaw is not None else (base / ".openclaw/openclaw.json")
    try:
        if openclaw_path.is_symlink() or not openclaw_path.is_file() or openclaw_path.stat().st_size > _MAX_OPENCLAW_BYTES:
            return None
        data = json.loads(openclaw_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    allow = (
        data.get("channels", {})
        .get("telegram", {})
        .get("accounts", {})
        .get("butler", {})
        .get("allowFrom", [])
    )
    if not isinstance(allow, list):
        return None
    ids = [parsed for item in allow if (parsed := _parse_telegram_id(item)) is not None]
    return ids[0] if len(ids) == 1 else None
