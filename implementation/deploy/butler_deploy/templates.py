"""Host-specific template placeholder resolution and deterministic rendering."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Mapping

HOME_PLACEHOLDER = "{{HOME}}"
OWNER_TELEGRAM_ID_PLACEHOLDER = "{{OWNER_TELEGRAM_ID}}"
PLACEHOLDERS = (HOME_PLACEHOLDER, OWNER_TELEGRAM_ID_PLACEHOLDER)

_TELEGRAM_ID_RE = re.compile(r"-?[0-9]{5,20}")
_MAX_RUNTIME_BYTES = 65536
_MAX_OPENCLAW_BYTES = 2 * 1024 * 1024
_RUNTIME_SCHEMA = 1


class TemplateResolutionError(RuntimeError):
    """Raised when a tracked template requires a host value that cannot be resolved."""


def find_placeholders(content: bytes) -> set[str]:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return set()
    return {token for token in PLACEHOLDERS if token in text}


def _parse_telegram_id(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if text.startswith("telegram:"):
        text = text.removeprefix("telegram:").strip()
    return text if _TELEGRAM_ID_RE.fullmatch(text) else None


def _read_runtime_json(home: Path, env: Mapping[str, str]) -> dict:
    override = env.get("BUTLER_RUNTIME_CONFIG", "").strip()
    if override:
        if override.startswith("~/"):
            target = home / override[2:]
        elif override == "~":
            target = home
        else:
            target = Path(override).expanduser()
    else:
        target = home / ".local/share/butler-core/runtime.json"
    try:
        if target.is_symlink() or not target.is_file() or target.stat().st_size > _MAX_RUNTIME_BYTES:
            return {}
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    schema = data.get("schema")
    if schema is not None and not (type(schema) is int and schema == _RUNTIME_SCHEMA):
        return {}
    return data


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


def resolve_owner_telegram_id(
    home: Path,
    env: Mapping[str, str] | None = None,
) -> str | None:
    source = os.environ if env is None else env
    resolved_home = Path(home).expanduser().resolve()

    override = _parse_telegram_id(source.get("BUTLER_OWNER_TELEGRAM_ID"))
    if override is not None:
        return override

    configured = _parse_telegram_id(_read_runtime_json(resolved_home, source).get("owner_telegram_id"))
    if configured is not None:
        return configured

    return _owner_from_openclaw(resolved_home / ".openclaw/openclaw.json")


def resolve_host_values(
    home: Path,
    env: Mapping[str, str] | None = None,
) -> dict[str, str | None]:
    resolved_home = Path(home).expanduser().resolve()
    return {
        "HOME": str(resolved_home),
        "OWNER_TELEGRAM_ID": resolve_owner_telegram_id(resolved_home, env=env),
    }


def render_bytes(
    content: bytes,
    *,
    is_template: bool,
    values: Mapping[str, str | None],
    label: str = "",
) -> bytes:
    if not is_template:
        return content
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TemplateResolutionError(f"template {label or '<unnamed>'} is not valid UTF-8: {exc}") from exc

    if HOME_PLACEHOLDER in text:
        home_value = values.get("HOME")
        if not home_value:
            raise TemplateResolutionError(f"template {label} requires {HOME_PLACEHOLDER}, but HOME is unavailable")
        text = text.replace(HOME_PLACEHOLDER, home_value)

    if OWNER_TELEGRAM_ID_PLACEHOLDER in text:
        owner_value = values.get("OWNER_TELEGRAM_ID")
        if not owner_value:
            raise TemplateResolutionError(
                f"template {label} requires {OWNER_TELEGRAM_ID_PLACEHOLDER}, but no owner Telegram ID "
                "could be resolved from BUTLER_OWNER_TELEGRAM_ID, runtime.json, or single-owner openclaw.json"
            )
        text = text.replace(OWNER_TELEGRAM_ID_PLACEHOLDER, owner_value)

    for token in PLACEHOLDERS:
        if token in text:
            raise TemplateResolutionError(f"template {label} still contains unrendered placeholder {token}")

    return text.encode("utf-8")
