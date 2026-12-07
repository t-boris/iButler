"""Resolve an actual recent owner message; never trust model-supplied requests."""
import datetime as dt
import json
from pathlib import Path

from . import runtime_config


def owner_id() -> str:
    """Resolve the owner's numeric Telegram id from shared runtime configuration (BUG-043)."""
    value = runtime_config.owner_telegram_id()
    if not value:
        raise ValueError("owner route unavailable")
    return value


def session_key(owner: str | None = None) -> str:
    resolved = owner_id() if owner is None else owner
    return "agent:butler:telegram:direct:" + resolved


def latest(root=None, now=None):
    owner = owner_id()
    key = session_key(owner)
    root = Path(root or Path.home() / ".openclaw/agents/butler/sessions").resolve()
    now = dt.datetime.now(dt.timezone.utc).timestamp() if now is None else now
    sessions = json.loads((root / "sessions.json").read_text())
    if key not in sessions:
        raise ValueError("owner route unavailable")
    record = sessions[key]
    delivery, origin = record.get("deliveryContext", {}), record.get("origin", {})
    if (delivery != {"channel": "telegram", "to": "telegram:" + owner, "accountId": "butler"}
            or origin.get("from") != "telegram:" + owner or origin.get("to") != "telegram:" + owner
            or origin.get("accountId") != "butler" or origin.get("chatType") != "direct"):
        raise ValueError("owner route unavailable")
    path = Path(record["sessionFile"])
    if path.is_symlink() or path.resolve().parent != root or path.suffix != ".jsonl":
        raise ValueError("owner session unavailable")
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 262144))
        data = stream.read(262144)
    lines = data.splitlines()
    if size > 262144: lines = lines[1:]
    for line in reversed(lines):
        try: value = json.loads(line)
        except (ValueError, UnicodeDecodeError): continue
        message = value.get("message", {})
        if message.get("role") != "user": continue
        # A newer non-Telegram or stale user message invalidates the old one.
        at = dt.datetime.fromisoformat(value["timestamp"].replace("Z", "+00:00")).timestamp()
        text, msg_key = message.get("content"), value.get("id")
        if (message.get("sourceChannel") != "telegram" or not 0 <= now - at <= 600 or
                not isinstance(text, str) or not 1 <= len(text) <= 8000 or
                not isinstance(msg_key, str) or not 1 <= len(msg_key) <= 100):
            raise ValueError("no fresh explicit owner message")
        return {"id": "telegram:" + msg_key, "text": text, "at": at}
    raise ValueError("no fresh explicit owner message")
