"""Shared runtime environment configuration (BUG-043).

Reads and writes ``~/.local/share/butler-core/runtime.json`` (overridable via
``BUTLER_RUNTIME_CONFIG``) so Swift launchers, Python adapters, deploy/verify
scripts and installed workspace scripts share a single source for:

* ``node_bin``: directory containing the ``node`` executable (never pinned to one version);
* ``owner_telegram_id``: numeric Telegram chat/user id of the owner.

Resolution precedence for each value:
1. Environment variable override (``BUTLER_NODE_BIN``, ``BUTLER_OWNER_TELEGRAM_ID``);
2. ``runtime.json`` (schema 1);
3. Safe dynamic discovery (newest OpenClaw-compatible ``~/.nvm/versions/node`` —
   ``v24.16+``/``v26.1+`` first, then legacy ``v22.*`` — then standard PATH
   locations for Node; single-owner ``allowFrom`` in ``~/.openclaw/openclaw.json`` for the
   owner Telegram id).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Mapping

SCHEMA = 1
_TELEGRAM_ID_RE = re.compile(r"-?[0-9]{5,20}")
_NVM_VERSION_RE = re.compile(r"^v(\d+)\.(\d+)(?:\.(\d+))?$")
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
    base = Path(home).expanduser() if home is not None else home_dir(env)
    override = source.get("BUTLER_RUNTIME_CONFIG", "").strip()
    if override:
        if override.startswith("~/"):
            return base / override[2:]
        if override == "~":
            return base
        return Path(override).expanduser()
    return base / ".local/share/butler-core/runtime.json"


def _valid_schema(value: object) -> bool:
    return value is None or (type(value) is int and value == SCHEMA)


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
    if not _valid_schema(data.get("schema")):
        return {}
    return data


def _normalize_node_bin(raw: object, *, home: Path | None = None) -> Path | None:
    if not isinstance(raw, (str, Path)):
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
    if not path.is_absolute():
        return None
    if path.name == "node" or path.is_file():
        return path.parent
    return path


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _nvm_node_rank(name: str) -> tuple[int, int, int, int] | None:
    match = _NVM_VERSION_RE.fullmatch(name)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    if (major == 24 and minor >= 16) or (major == 26 and minor >= 1):
        return (2, major, minor, patch)
    if major == 22:
        return (1, major, minor, patch)
    return None


def _nvm_node_bins(home: Path) -> list[Path]:
    root = home / ".nvm/versions/node"
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    found: list[tuple[tuple[int, int, int, int], Path]] = []
    for entry in entries:
        rank = _nvm_node_rank(entry.name)
        if rank is None:
            continue
        bin_dir = entry / "bin"
        if _is_executable(bin_dir / "node"):
            found.append((rank, bin_dir))
    found.sort(key=lambda item: item[0], reverse=True)
    return [bin_dir for _, bin_dir in found]


def node_bin_dir(*, home: Path | None = None, config: Path | None = None,
                 env: Mapping[str, str] | None = None) -> Path | None:
    source = os.environ if env is None else env
    base = Path(home).expanduser() if home is not None else home_dir(env)

    override = _normalize_node_bin(source.get("BUTLER_NODE_BIN"), home=base)
    if override is not None:
        return override

    configured = _normalize_node_bin(load_config(config, home=base, env=source).get("node_bin"), home=base)
    if configured is not None and _is_executable(configured / "node"):
        return configured

    for candidate in _nvm_node_bins(base):
        return candidate

    for candidate in (base / ".openclaw/tools/node/bin", base / ".nvm/current/bin"):
        if _is_executable(candidate / "node"):
            return candidate

    which_path = source.get("PATH")
    found = shutil.which("node", path=which_path) if which_path is not None else shutil.which("node")
    if found:
        return Path(found).parent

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


def _owner_from_openclaw(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_OPENCLAW_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    node: object = data
    for key in ("channels", "telegram", "accounts", "butler"):
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    allow = node.get("allowFrom") if isinstance(node, dict) else None
    if not isinstance(allow, list):
        return None
    ids = [parsed for item in allow if (parsed := _parse_telegram_id(item)) is not None]
    return ids[0] if len(ids) == 1 else None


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
    return _owner_from_openclaw(openclaw_path)


def build_path(*entries: str | Path | None) -> str:
    seen: set[str] = set()
    parts: list[str] = []
    for entry in entries:
        if entry is None:
            continue
        for item in str(entry).split(":"):
            item = item.strip()
            if item and item not in seen:
                seen.add(item)
                parts.append(item)
    return ":".join(parts)


def write_config(path: Path | None = None, *, node_bin: str | Path | None = None,
                 owner_id: str | None = None, home: Path | None = None,
                 env: Mapping[str, str] | None = None, openclaw: Path | None = None) -> tuple[Path, dict]:
    """Write ``runtime.json`` atomically (mode 0600), preserving valid resolved settings."""
    source = os.environ if env is None else env
    base = Path(home).expanduser() if home is not None else home_dir(env)
    target = Path(path).expanduser() if path is not None else config_path(home=base, env=source)

    resolved_node = (
        _normalize_node_bin(node_bin, home=base)
        if node_bin is not None
        else node_bin_dir(home=base, config=target, env=source)
    )
    resolved_owner = (
        _parse_telegram_id(owner_id)
        if owner_id is not None
        else owner_telegram_id(home=base, config=target, env=source, openclaw=openclaw)
    )
    payload: dict[str, object] = {"schema": SCHEMA}
    if resolved_node is not None:
        payload["node_bin"] = str(resolved_node)
    if resolved_owner is not None:
        payload["owner_telegram_id"] = resolved_owner

    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=".runtime.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, indent=2) + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target, payload
