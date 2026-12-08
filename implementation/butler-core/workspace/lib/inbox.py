"""Inbox buffer — unified store of incoming messages (Telegram + WhatsApp) for the
2×/day classifier (Phase 3, Boris 2026-05-30).

Two feeders fill ONE buffer; the classifier drains it (both call `buffer_message`):
  • Telegram — `bin/tg-userbot` (Telethon, live events over the WHOLE account)
    buffers every incoming message (minus blocklist). Live + 3-day window.
  • WhatsApp — openclaw has NO read/history API (verified: `message read` is
    unsupported for whatsapp). The only path is openclaw's LIVE delivery of
    allowlisted WA chats to the butler agent, which then buffers them via
    `./bin/butler-inbox add` (forward-only; no history backfill).

The classifier reads `pending()` (unprocessed, ≤3 days), classifies each message,
auto-routes updates into the vault, then `mark_processed(ids)`. The buffer is
workspace-local (NON-vault), append-only JSONL, pruned after processing.

Scope rule (Boris): all NEW (unprocessed) messages, **max 3 days back**. Older
messages are never (re)processed — bounds catch-up after downtime.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
from typing import Optional

WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
INBOX_DIR = WORKSPACE / "state" / "inbox"
BUFFER = INBOX_DIR / "buffer.jsonl"          # append-only raw messages

MAX_AGE_DAYS = 3          # never process anything older than this
PRUNE_KEEP_DAYS = 7       # auto-prune processed rows older than this on rewrite


# ── time helpers ────────────────────────────────────────────────────
def _now() -> dt.datetime:
    return dt.datetime.now()


def _parse_ts(ts) -> Optional[dt.datetime]:
    """Best-effort parse of an ISO/epoch timestamp to a naive local datetime."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        # epoch seconds (or ms)
        v = float(ts)
        if v > 1e12:
            v /= 1000.0
        try:
            return dt.datetime.fromtimestamp(v)
        except (OSError, OverflowError, ValueError):
            return None
    s = str(ts).strip().replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(s)
        return d.replace(tzinfo=None)  # compare naively in local time
    except ValueError:
        return None


def _within_age(ts_iso: str, max_age_days: int = MAX_AGE_DAYS) -> bool:
    d = _parse_ts(ts_iso)
    if d is None:
        return True  # if we can't parse, keep it (don't silently drop)
    return d >= _now() - dt.timedelta(days=max_age_days)


# ── message id (dedup key) ──────────────────────────────────────────
def message_key(platform: str, source_id: str, msg_id, text: str) -> str:
    """Stable id for dedup. Uses platform+chat+msg_id when msg_id is known,
    else a content hash (covers feeders without a native id)."""
    if msg_id not in (None, "", 0):
        raw = f"{platform}:{source_id}:{msg_id}"
    else:
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        raw = f"{platform}:{source_id}:{h}"
    return raw


# ── buffer io ───────────────────────────────────────────────────────
# BUG-028: stat-keyed lightweight index keeps steady-state dedup and catch-up checks O(1)
# without re-reading or parsing buffer.jsonl on every incoming message.
_cache_path: Optional[Path] = None
_cache_stat: Optional[tuple[int, int, int]] = None
_cache_keys: set[str] = set()
_cache_has_unadmitted: bool = False


def _buffer_stat() -> Optional[tuple[int, int, int]]:
    try:
        st = BUFFER.stat()
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _ensure_cache() -> None:
    global _cache_path, _cache_stat, _cache_keys, _cache_has_unadmitted
    stat = _buffer_stat()
    if _cache_path == BUFFER and _cache_stat == stat:
        return
    keys: set[str] = set()
    has_unadmitted = False
    if stat is not None:
        try:
            with open(BUFFER, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    key = row.get("key")
                    if key is not None:
                        keys.add(key)
                    if row.get("core_admitted") is False:
                        has_unadmitted = True
        except FileNotFoundError:
            stat = None
            keys = set()
            has_unadmitted = False
    _cache_path = BUFFER
    _cache_stat = stat
    _cache_keys = keys
    _cache_has_unadmitted = has_unadmitted


def _update_cache_from_rows(rows: list[dict]) -> None:
    global _cache_path, _cache_stat, _cache_keys, _cache_has_unadmitted
    _cache_path = BUFFER
    _cache_stat = _buffer_stat()
    _cache_keys = {r["key"] for r in rows if r.get("key") is not None}
    _cache_has_unadmitted = any(r.get("core_admitted") is False for r in rows)


def _record_append(key: str, unadmitted: bool,
                   prev_stat: Optional[tuple[int, int, int]], written_bytes: int) -> None:
    global _cache_path, _cache_stat, _cache_keys, _cache_has_unadmitted
    new_stat = _buffer_stat()
    same_chain = (
        new_stat is not None
        and (
            (prev_stat is None and new_stat[2] == written_bytes)
            or (prev_stat is not None and new_stat[0] == prev_stat[0]
                and new_stat[2] == prev_stat[2] + written_bytes)
        )
    )
    if same_chain and _cache_path == BUFFER:
        _cache_keys.add(key)
        if unadmitted:
            _cache_has_unadmitted = True
        _cache_stat = new_stat
    else:
        _cache_path = None
        _cache_stat = None


def _has_unadmitted() -> bool:
    _ensure_cache()
    return _cache_has_unadmitted


def _read_buffer() -> list[dict]:
    if not BUFFER.exists():
        return []
    out = []
    with open(BUFFER, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _write_buffer(rows: list[dict]) -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BUFFER.with_suffix(".jsonl.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(BUFFER)
    _update_cache_from_rows(rows)


def _existing_keys() -> set[str]:
    _ensure_cache()
    return _cache_keys


# ───────────────────────────────────────────────────────────────────
# butler-core path (W7, inventory 8 and 9): every buffered message is also an
# event in the core's ingest store under its stable key, as metadata only — the
# text stays in this buffer on this Mac (privacy raw_local_only). The buffer is
# written first; a core that does not answer leaves the row marked unadmitted
# and the next call catches up, so the core sees every message within a minute
# of the next activity (REQ-025).
# ───────────────────────────────────────────────────────────────────
ADMIT_WAIT_SECONDS = 2.0
CATCH_UP_LIMIT = 50


def _core():
    try:
        from lib import butler_core_client
    except ImportError:
        return None
    return butler_core_client


def core_switched() -> bool:
    core = _core()
    return bool(core and core.switched("ingest"))


def _safe_id(value: str) -> str:
    import re
    cleaned = re.sub(r"[^A-Za-z0-9:._@/+=-]", "_", str(value))
    return (cleaned if cleaned[:1].isalnum() else "x" + cleaned)[:200]


def _event(row: dict, kind: str = "message") -> dict:
    parsed = _parse_ts(row.get("ts"))
    occurred = parsed.timestamp() if parsed else _now().timestamp()
    return {"source": _safe_id("ingest:" + row["platform"]), "kind": kind, "occurred_at": occurred,
            "persona": "butler", "conversation": _safe_id(f"{row['platform']}:{row['source_id']}"),
            "dedup_key": row["key"] + (":processed" if kind == "message.processed" else ""),
            "privacy": "raw_local_only",
            "payload": {"platform": row["platform"], "source_id": str(row["source_id"]), "chars": len(row.get("text") or ""),
                        "from_self": bool(row.get("from_self")), "sender_present": bool(row.get("sender")),
                        "link_present": bool(row.get("link")), "source_title_chars": len(row.get("source_title") or "")}}


def _admit(core, row: dict, kind: str = "message") -> bool:
    try:
        core.Client().call_waiting("ingest.admit", ADMIT_WAIT_SECONDS, event=_event(row, kind))
        return True
    except Exception:
        return False


def admit_unadmitted(limit: int = CATCH_UP_LIMIT) -> int:
    """Admit rows the core has not seen yet (it was down at buffer time). Returns how many it took."""
    core = _core()
    if not core_switched():
        return 0
    if not _has_unadmitted():
        return 0
    rows = _read_buffer()
    taken = 0
    for row in rows:
        if row.get("core_admitted") is False and taken < limit:
            if _admit(core, row):
                row["core_admitted"] = True
                taken += 1
            else:
                break
    if taken:
        _write_buffer(rows)
    return taken


def buffer_message(platform: str, source_id: str, text: str, *,
                   source_title: str = "", sender: str = "",
                   ts: Optional[str] = None, msg_id=None, link: str = "",
                   from_self: bool = False) -> bool:
    """Append an incoming message to the buffer. Deduped by message_key; messages
    older than MAX_AGE_DAYS or empty are dropped. Returns True if newly buffered.

    `from_self`=True means BORIS sent it (outgoing); False means the other party.
    A chat is a DIALOG — the classifier needs the direction to attribute facts to the
    right speaker (who is asking whom)."""
    text = (text or "").strip()
    if not text:
        return False
    ts = ts or _now().isoformat(timespec="seconds")
    if not _within_age(ts):
        return False
    key = message_key(platform, source_id, msg_id, text)
    if key in _existing_keys():
        return False
    row = {
        "key": key, "platform": platform, "source_id": str(source_id),
        "source_title": source_title, "sender": sender, "from_self": bool(from_self),
        "ts": ts, "text": text, "link": link, "processed": False,
        "buffered_at": _now().isoformat(timespec="seconds"),
    }
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    if core_switched():
        admit_unadmitted()
        row["core_admitted"] = _admit(_core(), row)
    prev_stat = _cache_stat if _cache_path == BUFFER else None
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with open(BUFFER, "a", encoding="utf-8") as f:
        f.write(line)
    _record_append(key, row.get("core_admitted") is False, prev_stat, len(line.encode("utf-8")))
    return True


def pending(max_age_days: int = MAX_AGE_DAYS) -> list[dict]:
    """Unprocessed messages within the age window, oldest first."""
    admit_unadmitted()
    rows = [r for r in _read_buffer()
            if not r.get("processed") and _within_age(r.get("ts", ""), max_age_days)]
    rows.sort(key=lambda r: r.get("ts", ""))
    return rows


def mark_processed(keys) -> int:
    """Mark the given message keys processed. Returns how many flipped."""
    keyset = set(keys)
    rows = _read_buffer()
    n = 0
    for r in rows:
        if r.get("key") in keyset and not r.get("processed"):
            r["processed"] = True
            r["processed_at"] = _now().isoformat(timespec="seconds")
            n += 1
    if n:
        # BUG-028: drop processed rows older than PRUNE_KEEP_DAYS while rewriting,
        # keeping buffer.jsonl permanently bounded instead of growing forever.
        marked = [r for r in rows if r.get("key") in keyset and r.get("processed")]
        keep = [r for r in rows
                if not (r.get("processed") and not _within_age(r.get("ts", ""), PRUNE_KEEP_DAYS))]
        _write_buffer(keep)
        core = _core()
        if core_switched():
            # The classifier took these; the core keeps the fact without the text.
            for r in marked:
                _admit(core, r, "message.processed")
    return n


def prune(keep_days: int = 7) -> int:
    """Drop processed messages older than keep_days from the buffer. Returns dropped."""
    rows = _read_buffer()
    keep = []
    dropped = 0
    for r in rows:
        if r.get("processed") and not _within_age(r.get("ts", ""), keep_days):
            dropped += 1
        else:
            keep.append(r)
    if dropped:
        _write_buffer(keep)
    return dropped


def status() -> dict:
    rows = _read_buffer()
    pend = [r for r in rows if not r.get("processed")]
    by_platform: dict[str, int] = {}
    for r in pend:
        by_platform[r.get("platform", "?")] = by_platform.get(r.get("platform", "?"), 0) + 1
    return {"total_buffered": len(rows), "pending": len(pend),
            "pending_by_platform": by_platform}
