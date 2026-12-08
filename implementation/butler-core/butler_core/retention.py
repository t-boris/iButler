"""Scheduled retention janitor with owner authorization and safe preservation
(REQ-001, DEC-001, DEC-002, DEC-003, DEC-005, DEC-006, DEC-007).

Cleanup stays strictly inside owner-approved directories, never follows symlinks
outside them, preserves published videos, owner-marked items, and active or
unresolved work, saves durable reporting records before deleting eligible run or
dispatch folders, and enforces a 2 GB size cap exclusively on Butler's ``runs/``
directory after age-based cleanup.
"""
from __future__ import annotations

import copy
import ctypes
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from .diagnostics import mask_text
from .store import dumps, loads, new_id

CATEGORIES = (
    "butler_runs",
    "bamberg_runs",
    "dispatches",
    "media",
    "release_backups",
    "tmp",
    "config_backups",
    "butler_sessions",
    "cli_images",
    "delivery_dead_letters",
)

VALID_AGE_REFERENCES = ("completed_at", "mtime", "closed_at")
DEFAULT_BUTLER_RUNS_CAP_BYTES = 2 * 1024 * 1024 * 1024
ACTIVE_OPERATION_STATES = ("requested", "awaiting_approval", "dispatching", "running", "needs_reconciliation")

_KEEP_FILES = (".keep", ".butler-keep")
_KEEP_TAG_PREFIXES = ("keep", "butler-keep", "pinned")
_XATTR_USER_TAGS = "com.apple.metadata:_kMDItemUserTags"
_XATTR_NOFOLLOW = 0x0001

_CONFIG_BACKUP_RE = re.compile(r"^openclaw\.json\.(bak|pre-|before-)")
_CODEX_TOKENS_RE = re.compile(r"tokens\s+used\s*\r?\n\s*([0-9][0-9,]*)", re.IGNORECASE)

_VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
_RUN_TERMINAL_STATUSES = {
    "rendered", "completed", "complete", "succeeded", "success", "done",
    "published", "failed", "error", "aborted", "cancelled",
}
_RUN_ACTIVE_STATUSES = {"running", "rendering", "in_progress", "pending", "queued", "started", "publishing"}
_DISPATCH_TERMINAL_STATUSES = {
    "done", "completed", "complete", "succeeded", "success", "failed", "error",
    "timeout", "timed_out", "killed", "cancelled", "aborted", "stopped", "exited",
}
_DISPATCH_ACTIVE_STATUSES = {"running", "pending", "queued", "starting", "in_progress"}
_PUBLISH_PENDING_STATUSES = {"pending", "uploading", "queued", "in_progress", "uncertain", "publishing"}
_DELIVERY_FINAL_STATES = {"delivered", "failed", "cancelled"}
_MEDIA_BUCKETS = {"inbound", "outbound", "browser", "playback-transcode", "butler-news", "news-video"}
_SESSION_INACTIVE_SUFFIXES = (
    ".jsonl.migrated",
    ".jsonl.codex-app-server.json.migrated",
    ".trajectory-path.json",
)
_REF_ID_KEYS = {
    "dispatch_id", "run_id", "episode_id", "draft_id", "session_id", "record_id", "id",
}
_REF_PATH_KEYS = {
    "path", "file", "file_path", "run_dir", "dispatch_dir", "video", "media_path",
    "image", "image_path", "target_path", "output_path", "attachment",
}

_LIBC = None


def _get_darwin_libc():
    global _LIBC
    if _LIBC is None and sys.platform == "darwin":
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.getxattr.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        ]
        libc.getxattr.restype = ctypes.c_ssize_t
        _LIBC = libc
    return _LIBC


def _read_xattr(path: Path, name: str) -> bytes | None:
    if hasattr(os, "getxattr"):
        try:
            return os.getxattr(path, name, follow_symlinks=False)
        except OSError:
            return None
    if sys.platform != "darwin":
        return None
    libc = _get_darwin_libc()
    if libc is None:
        return None
    path_b = os.fsencode(path)
    name_b = name.encode("utf-8")
    size = libc.getxattr(path_b, name_b, None, 0, 0, _XATTR_NOFOLLOW)
    if size <= 0:
        return None
    buf = ctypes.create_string_buffer(size)
    got = libc.getxattr(path_b, name_b, buf, size, 0, _XATTR_NOFOLLOW)
    if got < 0:
        return None
    return buf.raw[:got]


def _default_dir(rel: str, home) -> str:
    if home is None:
        return f"~/{rel}"
    return str(Path(home) / rel)


def default_config(home=None) -> dict:
    """Return DEC-007 owner-approved retention defaults (all inactive by default)."""
    return {
        "time": "03:30",
        "zone": "America/Chicago",
        "butler_runs_cap_bytes": DEFAULT_BUTLER_RUNS_CAP_BYTES,
        "rules": {
            "butler_runs": {
                "directory": _default_dir(".openclaw/workspace-butler/runs", home),
                "retention_days": 14,
                "age_reference": "completed_at",
                "eligibility": "completed_butler_run_preserve_published_video",
                "enabled": False,
                "approved_hash": None,
            },
            "bamberg_runs": {
                "directory": _default_dir(".openclaw/workspace-bamberg-news/runs/news-video", home),
                "retention_days": 14,
                "age_reference": "completed_at",
                "eligibility": "completed_bamberg_run_preserve_published_video",
                "enabled": False,
                "approved_hash": None,
            },
            "dispatches": {
                "directory": _default_dir(".openclaw/workspace-butler/state/dispatches", home),
                "retention_days": 14,
                "age_reference": "completed_at",
                "eligibility": "completed_dispatch",
                "enabled": False,
                "approved_hash": None,
            },
            "media": {
                "directory": _default_dir(".openclaw/media", home),
                "retention_days": 30,
                "age_reference": "mtime",
                "eligibility": "unprotected_media",
                "enabled": False,
                "approved_hash": None,
            },
            "release_backups": {
                "directory": _default_dir(".local/share/butler-ambient/release-backups", home),
                "retention_days": 14,
                "keep_latest": 5,
                "age_reference": "mtime",
                "eligibility": "release_backup_keep_latest",
                "enabled": False,
                "approved_hash": None,
            },
            "tmp": {
                "directory": _default_dir(".openclaw/tmp", home),
                "retention_days": 14,
                "age_reference": "mtime",
                "eligibility": "expired_tmp",
                "enabled": False,
                "approved_hash": None,
            },
            "config_backups": {
                "directory": _default_dir(".openclaw", home),
                "retention_days": 30,
                "keep_latest": 5,
                "age_reference": "mtime",
                "eligibility": "openclaw_json_backup_keep_latest",
                "enabled": False,
                "approved_hash": None,
            },
            "butler_sessions": {
                "directory": _default_dir(".openclaw/agents/butler/sessions", home),
                "retention_days": 30,
                "age_reference": "mtime",
                "eligibility": "confirmed_inactive_butler_session",
                "enabled": False,
                "approved_hash": None,
            },
            "cli_images": {
                "directory": _default_dir(".openclaw/workspace-tetyana-dyck/.openclaw-cli-images", home),
                "retention_days": 14,
                "age_reference": "mtime",
                "eligibility": "eligible_cli_image",
                "enabled": False,
                "approved_hash": None,
            },
            "delivery_dead_letters": {
                "directory": _default_dir(".openclaw/delivery-queue/failed", home),
                "retention_days": 14,
                "age_reference": "closed_at",
                "eligibility": "closed_dead_letter_from_closure",
                "enabled": False,
                "approved_hash": None,
            },
        },
    }


def _norm_dir_str(value) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return os.path.normpath(stripped)


def rule_hash(rule: dict) -> str:
    """Canonical SHA-256 hash over owner-approved rule parameters."""
    if not isinstance(rule, dict):
        raise ValueError("rule must be a mapping")
    payload = {
        "directory": _norm_dir_str(rule.get("directory")),
        "retention_days": rule.get("retention_days"),
        "keep_latest": rule.get("keep_latest"),
        "age_reference": rule.get("age_reference"),
        "eligibility": rule.get("eligibility"),
        "butler_runs_cap_bytes": rule.get("butler_runs_cap_bytes"),
    }
    return hashlib.sha256(dumps(payload).encode("utf-8")).hexdigest()


def is_rule_complete(category: str, rule) -> tuple[bool, str]:
    """Validate that a category rule defines all required owner-approved fields."""
    if category not in CATEGORIES:
        return False, f"unknown category: {category}"
    if not isinstance(rule, dict):
        return False, "rule must be a mapping"
    directory = rule.get("directory")
    if not isinstance(directory, str) or not directory.strip():
        return False, "directory is required"
    retention_days = rule.get("retention_days")
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
        return False, "retention_days must be an integer >= 1"
    age_reference = rule.get("age_reference")
    if age_reference not in VALID_AGE_REFERENCES:
        return False, f"age_reference must be one of {', '.join(VALID_AGE_REFERENCES)}"
    eligibility = rule.get("eligibility")
    if not isinstance(eligibility, str) or not eligibility.strip():
        return False, "eligibility is required"
    keep_latest = rule.get("keep_latest")
    if keep_latest is not None and (isinstance(keep_latest, bool) or not isinstance(keep_latest, int) or keep_latest < 0):
        return False, "keep_latest must be an integer >= 0"
    cap = rule.get("butler_runs_cap_bytes")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
        return False, "butler_runs_cap_bytes must be an integer >= 1"
    return True, "complete"


def is_rule_active(category: str, rule, scenario_enabled: bool) -> tuple[bool, str]:
    """Return ``(True, 'active')`` only when scenario, completeness, enabled flag, and approval hash all hold."""
    if scenario_enabled is not True:
        return False, "scenario disabled"
    complete, reason = is_rule_complete(category, rule)
    if not complete:
        return False, f"incomplete rule: {reason}"
    if rule.get("enabled") is not True:
        return False, "rule inactive"
    approved = rule.get("approved_hash")
    if not approved or approved != rule_hash(rule):
        return False, "rule modified since last owner activation"
    return True, "active"


def activate_rules(retention_cfg: dict, categories=None) -> dict:
    """Return a copy of ``retention_cfg`` with selected complete rules activated and hashed."""
    if not isinstance(retention_cfg, dict):
        raise ValueError("retention_cfg must be a mapping")
    out = copy.deepcopy(retention_cfg)
    rules = out.get("rules")
    if not isinstance(rules, dict):
        raise ValueError("retention_cfg.rules must be a mapping")
    selected = list(CATEGORIES) if categories is None else list(categories)
    for cat in selected:
        if cat not in CATEGORIES:
            raise ValueError(f"unknown category: {cat}")
        rule = rules.get(cat)
        complete, reason = is_rule_complete(cat, rule)
        if not complete:
            raise ValueError(f"cannot activate incomplete rule for {cat}: {reason}")
    for cat in selected:
        rule = rules[cat]
        rule["enabled"] = True
        rule["approved_hash"] = rule_hash(rule)
    return out


# -- reporting record extraction & persistence (DEC-003, DEC-004) ----------------------


def extract_codex_tokens_from_text(text: str) -> int | None:
    """Extract the final ``tokens used\\n<N>`` integer count from Codex log text."""
    if not isinstance(text, str) or not text:
        return None
    matches = _CODEX_TOKENS_RE.findall(text)
    if not matches:
        return None
    try:
        return int(matches[-1].replace(",", ""))
    except ValueError:
        return None


def _read_tail_text(path: Path, max_bytes: int = 2 * 1024 * 1024) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as stream:
            if size > max_bytes:
                stream.seek(size - max_bytes)
            return stream.read().decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _read_json_dict(path: Path) -> tuple[bool, dict | None]:
    """Return ``(ok, data)``. ``ok`` is True and ``data`` is None if file does not exist."""
    if path.is_symlink():
        return False, None
    if not path.exists():
        return True, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return False, None
    if not isinstance(data, dict):
        return False, None
    return True, data


def _parse_timestamp(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        return num / 1000.0 if num > 1e12 else num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
            if num <= 0:
                return None
            return num / 1000.0 if num > 1e12 else num
        except ValueError:
            pass
        try:
            parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    return None


def _dispatch_completed_at(dispatch_dir: Path, meta: dict, result: dict) -> float:
    for container in (result, meta):
        for key in ("finished_at_ts", "completed_at_ts", "finished_at", "completed_at", "updated_at"):
            ts = _parse_timestamp(container.get(key))
            if ts is not None:
                return ts
    for fn in ("result.json", "meta.json"):
        fp = dispatch_dir / fn
        if fp.exists() and not fp.is_symlink():
            try:
                return fp.lstat().st_mtime
            except OSError:
                pass
    ts = _parse_timestamp(meta.get("started_at_ts") or meta.get("started_at"))
    if ts is not None:
        return ts
    return dispatch_dir.lstat().st_mtime


def _run_completed_at(run_dir: Path, run_data: dict | None, publish_data: dict | None = None) -> float:
    if isinstance(run_data, dict):
        for key in ("completed_at_ts", "finished_at_ts", "rendered_at_ts",
                    "completed_at", "finished_at", "rendered_at", "updated_at"):
            ts = _parse_timestamp(run_data.get(key))
            if ts is not None:
                return ts
    if isinstance(publish_data, dict):
        for key in ("published_at_ts", "published_at", "updated_at"):
            ts = _parse_timestamp(publish_data.get(key))
            if ts is not None:
                return ts
    for fn in ("SUCCESS", "run.json"):
        fp = run_dir / fn
        if fp.exists() and not fp.is_symlink():
            try:
                return fp.lstat().st_mtime
            except OSError:
                pass
    return run_dir.lstat().st_mtime


def extract_dispatch_record(dispatch_dir: Path) -> dict | None:
    """Build a compact durable reporting record for a dispatch folder."""
    dispatch_dir = Path(dispatch_dir)
    ok_meta, meta = _read_json_dict(dispatch_dir / "meta.json")
    if not ok_meta or meta is None:
        return None
    ok_res, result = _read_json_dict(dispatch_dir / "result.json")
    if not ok_res:
        result = {}
    result = result or {}

    dispatch_id = dispatch_dir.name
    raw_status = str(meta.get("status") or "").strip().lower()
    exit_code = result.get("exit_code")
    if raw_status in ("timeout", "timed_out"):
        outcome = "timeout"
    elif raw_status in ("killed", "cancelled", "aborted"):
        outcome = raw_status
    elif raw_status in ("failed", "error"):
        outcome = "failed"
    elif isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        outcome = "failed"
    elif raw_status in ("done", "completed", "complete", "succeeded", "success"):
        outcome = "succeeded"
    else:
        outcome = raw_status or "unknown"

    started_at = _parse_timestamp(meta.get("started_at_ts") or meta.get("started_at"))
    occurred_at = _dispatch_completed_at(dispatch_dir, meta, result)
    backend = meta.get("backend") or meta.get("tool")
    backend_str = str(backend).strip().lower() if backend else None
    model = meta.get("model") or result.get("model")
    input_tokens = result.get("input_tokens")
    output_tokens = result.get("output_tokens")
    total_tokens = result.get("total_tokens")
    token_source = None

    if total_tokens is not None and not isinstance(total_tokens, bool) and isinstance(total_tokens, (int, float)) and total_tokens > 0:
        total_tokens = int(total_tokens)
        token_source = "result.json"
    else:
        in_t = int(input_tokens) if isinstance(input_tokens, (int, float)) and not isinstance(input_tokens, bool) and input_tokens > 0 else 0
        out_t = int(output_tokens) if isinstance(output_tokens, (int, float)) and not isinstance(output_tokens, bool) and output_tokens > 0 else 0
        if in_t or out_t:
            total_tokens = in_t + out_t
            token_source = "result.json"
        else:
            total_tokens = None
            for log_name in ("stderr.log", "output.log"):
                log_path = dispatch_dir / log_name
                if log_path.is_file() and not log_path.is_symlink():
                    parsed_tokens = extract_codex_tokens_from_text(_read_tail_text(log_path))
                    if parsed_tokens is not None:
                        total_tokens = parsed_tokens
                        token_source = log_name
                        break
            if total_tokens is None:
                raw_total = result.get("total_tokens")
                if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool) and raw_total == 0:
                    total_tokens = 0
                    token_source = "result.json"

    if backend_str == "codex" and input_tokens == 0 and output_tokens == 0:
        input_tokens = None
        output_tokens = None

    cost = result.get("estimated_cost_usd")
    if cost is None:
        cost = result.get("cost_usd")
    if cost is None:
        cost = result.get("total_cost_usd")

    project_path = meta.get("project_path")
    record_meta = {
        "dispatch_id": str(meta.get("dispatch_id") or meta.get("id") or dispatch_id),
        "backend": backend_str,
        "model": str(model) if model is not None else None,
        "task_kind": str(meta["task_kind"]) if meta.get("task_kind") is not None else None,
        "project_path": str(project_path) if isinstance(project_path, str) and project_path.strip() else None,
        "started_at": started_at,
        "finished_at": float(occurred_at),
        "status": meta.get("status"),
        "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
        "duration_sec": result.get("duration_sec"),
        "input_tokens": input_tokens if isinstance(input_tokens, int) and not isinstance(input_tokens, bool) else None,
        "output_tokens": output_tokens if isinstance(output_tokens, int) and not isinstance(output_tokens, bool) else None,
        "total_tokens": total_tokens,
        "estimated_cost_usd": float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
    }
    if token_source is not None:
        record_meta["token_source"] = token_source

    return {
        "stable_id": f"dispatch:{dispatch_id}",
        "kind": "dispatch",
        "outcome": outcome,
        "occurred_at": float(occurred_at),
        "source_path": str(dispatch_dir),
        "meta": record_meta,
    }


def extract_run_record(run_dir: Path, kind: str) -> dict | None:
    """Build a compact durable reporting record for a Butler or Bamberg run folder."""
    run_dir = Path(run_dir)
    ok_run, run_data = _read_json_dict(run_dir / "run.json")
    if not ok_run:
        return None
    has_success = (run_dir / "SUCCESS").is_file() and not (run_dir / "SUCCESS").is_symlink()
    if run_data is None and not has_success:
        return None
    run_data = run_data or {}

    publish_dir = run_dir / "publish"
    yt_status = None
    tg_status = None
    pub_ts_source = None
    if publish_dir.is_dir() and not publish_dir.is_symlink():
        ok_yt, yt = _read_json_dict(publish_dir / "youtube.json")
        if ok_yt and yt is not None:
            yt_status = yt.get("status")
            pub_ts_source = pub_ts_source or yt
        ok_tg, tg = _read_json_dict(publish_dir / "telegram.json")
        if ok_tg and tg is not None:
            tg_status = tg.get("status")
            pub_ts_source = pub_ts_source or tg

    published = (yt_status == "published") or (tg_status == "published")
    raw_status = str(run_data.get("status") or "").strip().lower()
    if published:
        outcome = "published"
    elif raw_status in ("failed", "error", "aborted", "cancelled"):
        outcome = "failed"
    elif has_success or raw_status in ("rendered", "completed", "complete", "succeeded", "success", "done"):
        outcome = "succeeded"
    else:
        outcome = raw_status or "unknown"

    episode_id = str(run_data.get("episode_id") or run_dir.name)
    occurred_at = _run_completed_at(run_dir, run_data, pub_ts_source)
    warnings = run_data.get("warnings")
    tts_cost = run_data.get("estimated_tts_cost_usd")

    record_meta = {
        "run_name": run_dir.name,
        "episode_id": episode_id,
        "profile": run_data.get("profile"),
        "status": run_data.get("status") or ("succeeded" if has_success else None),
        "published": published,
        "youtube_status": yt_status,
        "telegram_status": tg_status,
        "duration_seconds": run_data.get("duration_seconds"),
        "tts_provider": run_data.get("tts_provider"),
        "estimated_tts_cost_usd": float(tts_cost) if isinstance(tts_cost, (int, float)) and not isinstance(tts_cost, bool) else None,
        "scene_count": run_data.get("scene_count"),
        "warning_count": len(warnings) if isinstance(warnings, list) else 0,
    }
    return {
        "stable_id": f"{kind}:{run_dir.name}",
        "kind": kind,
        "outcome": outcome,
        "occurred_at": float(occurred_at),
        "source_path": str(run_dir),
        "meta": record_meta,
    }


def save_reporting_record(store, record: dict) -> None:
    """Persist a compact reporting record durably into ``reporting_records``."""
    if not isinstance(record, dict):
        raise ValueError("record must be a mapping")
    stable_id = str(record["stable_id"])
    kind = str(record["kind"])
    outcome = str(record["outcome"])
    occurred_at = float(record["occurred_at"])
    saved_at = float(record["saved_at"]) if record.get("saved_at") is not None else float(store.clock())
    source_path = str(record["source_path"]) if record.get("source_path") is not None else None
    meta = record.get("meta")
    meta_text = meta if isinstance(meta, str) else dumps(meta or {})
    with store.transaction(guard=False) as db:
        db.execute(
            "INSERT INTO reporting_records(stable_id, kind, outcome, occurred_at, saved_at, source_path, meta) "
            "VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(stable_id) DO UPDATE SET "
            "kind=excluded.kind, outcome=excluded.outcome, occurred_at=excluded.occurred_at, "
            "saved_at=excluded.saved_at, source_path=excluded.source_path, meta=excluded.meta",
            (stable_id, kind, outcome, occurred_at, saved_at, source_path, meta_text),
        )


# -- containment, filesystem, protection, and active-work helpers ----------------------


def _resolve_dir(directory: str | Path, home: Path) -> Path:
    raw = str(directory).strip()
    if raw == "~":
        path = home
    elif raw.startswith("~/"):
        path = home / raw[2:]
    else:
        path = Path(raw).expanduser()
    return path.resolve(strict=False)


def _check_contained(path: Path, root: Path) -> tuple[bool, str | None]:
    if path.is_symlink():
        try:
            target = path.resolve(strict=False)
            target.relative_to(root)
        except (OSError, ValueError):
            return False, "symlink_outside_root"
        return False, "symlink_skipped"
    cur = path
    while True:
        if cur == root:
            break
        if cur.is_symlink():
            return False, "symlink_outside_root"
        parent = cur.parent
        if parent == cur:
            return False, "outside_approved_root"
        cur = parent
    try:
        resolved = path.resolve(strict=False)
        resolved.relative_to(root)
    except (OSError, ValueError):
        return False, "outside_approved_root"
    if resolved == root:
        return False, "approved_root_itself"
    return True, None


def _has_keep_xattr(path: Path) -> bool:
    raw = _read_xattr(path, _XATTR_USER_TAGS)
    if not raw:
        return False
    try:
        tags = plistlib.loads(raw)
    except Exception:
        return False
    if not isinstance(tags, (list, tuple)):
        return False
    for tag in tags:
        if not isinstance(tag, str):
            continue
        label = tag.split("\n", 1)[0].strip().lower()
        if any(label.startswith(prefix) for prefix in _KEEP_TAG_PREFIXES):
            return True
    return False


def _has_keep_marker(path: Path) -> bool:
    for marker in _KEEP_FILES:
        if os.path.lexists(path.parent / (path.name + marker)):
            return True
    if not path.is_symlink() and path.is_dir():
        for marker in _KEEP_FILES:
            if os.path.lexists(path / marker):
                return True
    return False


def _dir_contains_keep_marker(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    try:
        for current, dirs, files in os.walk(path, followlinks=False):
            here = Path(current)
            for name in files:
                if name in _KEEP_FILES or name.endswith(".keep") or name.endswith(".butler-keep"):
                    return True
            for name in list(dirs):
                if name in _KEEP_FILES or name.endswith(".keep") or name.endswith(".butler-keep"):
                    return True
                if (here / name).is_symlink():
                    dirs.remove(name)
    except OSError:
        return True  # unreadable -> err on safe side
    return False


def _is_pinned(path: Path, pins: set[Path]) -> bool:
    if not pins:
        return False
    resolved = path.resolve(strict=False)
    for pin in pins:
        if pin == resolved or pin in resolved.parents or resolved in pin.parents:
            return True
    return False


def _is_owner_marked(path: Path, root: Path, pins: set[Path], check_nested: bool = False) -> bool:
    if _is_pinned(path, pins):
        return True
    cur = path
    while True:
        if cur == root:
            break
        if _has_keep_marker(cur) or _has_keep_xattr(cur):
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if check_nested and not path.is_symlink() and path.is_dir():
        if _dir_contains_keep_marker(path):
            return True
    return False


def _is_lock_held(lock_path: Path) -> bool:
    if not os.path.lexists(lock_path) or lock_path.is_symlink():
        return False
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return True
        return True
    finally:
        os.close(fd)


def _is_pid_alive(pid) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_pid_file_alive(pid_path: Path) -> bool:
    if not os.path.lexists(pid_path) or pid_path.is_symlink():
        return False
    try:
        text = pid_path.read_text(encoding="utf-8").strip()
    except OSError:
        return True  # unreadable pid file -> uncertain/active
    if not text:
        return False
    try:
        pid = int(text.splitlines()[0].strip())
    except ValueError:
        return True  # malformed pid file -> uncertain/active
    return _is_pid_alive(pid)


def _entry_size(path: Path) -> int:
    """Calculate total bytes under ``path`` without following symlinks."""
    if path.is_symlink():
        return 0
    try:
        st = path.lstat()
    except OSError:
        return 0
    if not path.is_dir():
        return st.st_size
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _sha256_file(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _safe_unlink(path: Path, root: Path) -> int:
    ok, reason = _check_contained(path, root)
    if not ok:
        raise PermissionError(f"refusing to unlink outside approved root ({reason}): {path}")
    size = path.lstat().st_size
    path.unlink()
    return size


def _safe_rmtree(path: Path, root: Path) -> int:
    ok, reason = _check_contained(path, root)
    if not ok:
        raise PermissionError(f"refusing to delete directory outside approved root ({reason}): {path}")
    if path.is_symlink() or not path.is_dir():
        raise PermissionError(f"refusing rmtree on non-directory or symlink: {path}")
    freed = 0

    def _walk(cur: Path):
        nonlocal freed
        with os.scandir(cur) as it:
            entries = list(it)
        for entry in entries:
            child = Path(entry.path)
            if entry.is_symlink():
                # Never follow symlinks; unlink the link inside the approved tree only.
                os.unlink(child)
            elif entry.is_dir(follow_symlinks=False):
                _walk(child)
            else:
                freed += entry.stat(follow_symlinks=False).st_size
                os.unlink(child)
        os.rmdir(cur)

    _walk(path)
    return freed


def _is_marker_filename(name: str) -> bool:
    return name in _KEEP_FILES or name.endswith(".keep") or name.endswith(".butler-keep")


def _human_bytes(num: int) -> str:
    val = float(max(0, int(num)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val):,} B"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{num:,} B"


def format_report(result: dict, diagnostics=None) -> str:
    """Format a concise, masked human-readable retention report (no raw secrets)."""
    mask = diagnostics.mask if diagnostics is not None else mask_text
    dry = bool(result.get("dry_run"))
    trigger = result.get("trigger") or ("dry_run" if dry else "scheduled")
    lines = []
    if dry:
        candidates = result.get("candidates") or []
        total_b = int(result.get("total_candidate_bytes") or 0)
        lines.append(f"Retention dry run: {len(candidates)} candidate(s), {_human_bytes(total_b)} reclaimable")
        for item in candidates[:25]:
            lines.append(
                f"- [{item['category']}] {item['action']} {item['path']} "
                f"({_human_bytes(item['bytes'])}; rule={item['rule']})"
            )
        if len(candidates) > 25:
            lines.append(f"- ... and {len(candidates) - 25} more candidate(s)")
    else:
        removed = result.get("removed") or []
        removed_b = int(result.get("removed_bytes") or 0)
        lines.append(
            f"Retention cleanup ({trigger}): removed {len(removed)} item(s), "
            f"{_human_bytes(removed_b)} freed"
        )
        for item in removed[:25]:
            lines.append(
                f"- removed [{item['category']}] {item['action']} {item['path']} "
                f"({_human_bytes(item['bytes'])}; rule={item['rule']})"
            )
        if len(removed) > 25:
            lines.append(f"- ... and {len(removed) - 25} more removed item(s)")

    failed = result.get("failed") or []
    if failed:
        lines.append(f"Failures/deferred ({len(failed)}):")
        for item in failed[:15]:
            err = f": {item['error']}" if item.get("error") else ""
            lines.append(f"- [{item['category']}] {item['path']} ({item['reason']}{err})")
        if len(failed) > 15:
            lines.append(f"- ... and {len(failed) - 15} more failure(s)")

    skipped = result.get("skipped") or []
    if skipped:
        counts: dict[str, int] = {}
        for item in skipped:
            reason = str(item.get("reason") or "skipped")
            counts[reason] = counts.get(reason, 0) + 1
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        lines.append(f"Skipped ({len(skipped)}): {summary}")

    inactive = result.get("inactive_categories") or []
    if inactive:
        lines.append(f"Inactive categories ({len(inactive)}): {', '.join(inactive)}")

    cap = result.get("butler_runs_cap_bytes")
    rem = result.get("butler_runs_projected_bytes" if dry else "butler_runs_remaining_bytes")
    missed = result.get("butler_runs_cap_missed_reason")
    if rem is not None and cap is not None:
        label = "projected" if dry else "remaining"
        if missed:
            lines.append(
                f"Butler runs/ size cap MISSED: {label} {_human_bytes(rem)} > cap {_human_bytes(cap)} — {missed}"
            )
        else:
            lines.append(f"Butler runs/ size: {label} {_human_bytes(rem)} (cap {_human_bytes(cap)})")

    return mask("\n".join(lines))


# -- RetentionJanitor ------------------------------------------------------------------


class RetentionJanitor:
    """Owner-authorized scheduled retention janitor for Butler."""

    def __init__(
        self,
        store,
        diagnostics,
        config_provider,
        *,
        notify=None,
        clock=time.time,
        home=None,
        butler_agent_db=None,
        record_saver=None,
    ):
        self.store = store
        self.diagnostics = diagnostics
        self.config_provider = config_provider
        self.notify = notify
        self.clock = clock
        self.home = Path(home).expanduser().resolve(strict=False) if home is not None else Path.home().resolve(strict=False)
        self.butler_agent_db = Path(butler_agent_db).expanduser() if butler_agent_db is not None else None
        self.record_saver = record_saver if record_saver is not None else (lambda record: save_reporting_record(self.store, record))
        self._lock = threading.Lock()

    # -- owner controls & queries ------------------------------------------------------

    def pin(self, path, actor: str, reason: str = "") -> dict:
        if not actor or not isinstance(actor, str):
            raise ValueError("actor is required")
        norm = str(_resolve_dir(path, self.home))
        now = float(self.clock())
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO retention_pins(path, reason, actor, created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET reason=excluded.reason, actor=excluded.actor, created_at=excluded.created_at",
                (norm, str(reason or ""), actor, now),
            )
        return {"path": norm, "actor": actor, "reason": str(reason or ""), "created_at": now}

    def unpin(self, path) -> dict:
        norm = str(_resolve_dir(path, self.home))
        raw = str(path)
        with self.store.transaction(guard=False) as db:
            cur = db.execute("DELETE FROM retention_pins WHERE path=? OR path=?", (norm, raw))
            removed = cur.rowcount > 0
        return {"path": norm, "removed": removed}

    def list_pins(self) -> list[dict]:
        rows = self.store.query(
            "SELECT path, reason, actor, created_at FROM retention_pins ORDER BY created_at DESC, path ASC"
        )
        return [dict(r) for r in rows]

    def close_dead_letter(self, record_id: str, actor: str, disposition: str = "owner_closed", reason: str = "") -> dict:
        record_id = str(record_id or "").strip()
        actor = str(actor or "").strip()
        disposition = str(disposition or "").strip()
        if not record_id:
            raise ValueError("record_id is required")
        if not actor:
            raise ValueError("actor is required")
        if not disposition or disposition.lower() in ("open", "uncertain", "pending"):
            raise ValueError("disposition must be a final closure status")
        now = float(self.clock())
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO dead_letter_closures(record_id, disposition, closed_at, actor, reason) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(record_id) DO UPDATE SET "
                "disposition=excluded.disposition, closed_at=excluded.closed_at, "
                "actor=excluded.actor, reason=excluded.reason",
                (record_id, disposition, now, actor, str(reason or "")),
            )
        return {
            "record_id": record_id,
            "disposition": disposition,
            "closed_at": now,
            "actor": actor,
            "reason": str(reason or ""),
        }

    def history(self, limit: int = 10) -> list[dict]:
        rows = self.store.query(
            "SELECT id, started_at, finished_at, dry_run, trigger, removed_count, removed_bytes, "
            "skipped_count, failed_count, butler_runs_remaining_bytes, butler_runs_cap_missed_reason, summary "
            "FROM retention_runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        out = []
        for r in rows:
            item = dict(r)
            item["dry_run"] = bool(item["dry_run"])
            try:
                item["summary"] = loads(item["summary"], {})
            except ValueError:
                pass
            out.append(item)
        return out

    def status(self) -> dict:
        scenario_enabled, cfg = self._get_config()
        rules = cfg.get("rules") if isinstance(cfg.get("rules"), dict) else {}
        cat_status = {}
        for cat in CATEGORIES:
            rule = rules.get(cat)
            complete, comp_reason = is_rule_complete(cat, rule)
            active, act_reason = is_rule_active(cat, rule, scenario_enabled)
            cat_status[cat] = {
                "active": active,
                "reason": act_reason,
                "complete": complete,
                "complete_reason": comp_reason,
                "enabled": bool(isinstance(rule, dict) and rule.get("enabled") is True),
                "directory": rule.get("directory") if isinstance(rule, dict) else None,
                "retention_days": rule.get("retention_days") if isinstance(rule, dict) else None,
                "keep_latest": rule.get("keep_latest") if isinstance(rule, dict) else None,
            }
        recent = self.history(limit=1)
        pin_row = self.store.one("SELECT COUNT(*) FROM retention_pins")
        return {
            "scenario_enabled": scenario_enabled,
            "schedule": {
                "time": cfg.get("time") or "03:30",
                "zone": cfg.get("zone") or "America/Chicago",
            },
            "butler_runs_cap_bytes": self._effective_cap_bytes(cfg),
            "categories": cat_status,
            "last_run": recent[0] if recent else None,
            "last_day": self.store.meta("retention_last_day"),
            "pin_count": int(pin_row[0]) if pin_row else 0,
        }

    # -- config & active-context helpers -----------------------------------------------

    def _get_config(self) -> tuple[bool, dict]:
        provided = self.config_provider()
        if not isinstance(provided, tuple) or len(provided) != 2:
            raise ValueError("config_provider must return (scenario_enabled, retention_cfg)")
        scenario_enabled, cfg = provided
        if cfg is None:
            cfg = default_config(home=self.home)
        elif not isinstance(cfg, dict):
            raise ValueError("retention_cfg must be a mapping")
        return bool(scenario_enabled), cfg

    @staticmethod
    def _effective_cap_bytes(cfg: dict) -> int:
        rules = cfg.get("rules") if isinstance(cfg.get("rules"), dict) else {}
        br = rules.get("butler_runs") if isinstance(rules.get("butler_runs"), dict) else {}
        cap = br.get("butler_runs_cap_bytes")
        if cap is None:
            cap = cfg.get("butler_runs_cap_bytes", DEFAULT_BUTLER_RUNS_CAP_BYTES)
        return int(cap)

    def _load_pins(self) -> set[Path]:
        rows = self.store.query("SELECT path FROM retention_pins")
        return {_resolve_dir(r["path"], self.home) for r in rows if r["path"]}

    def _load_active_operation_refs(self) -> tuple[set[Path], set[str]]:
        placeholders = ",".join("?" for _ in ACTIVE_OPERATION_STATES)
        rows = self.store.query(
            f"SELECT id, target, params, result FROM operations WHERE state IN ({placeholders})",
            ACTIVE_OPERATION_STATES,
        )
        paths: set[Path] = set()
        ids: set[str] = set()

        def _extract(value, key=None):
            if isinstance(value, dict):
                for k, v in value.items():
                    _extract(v, str(k).lower())
            elif isinstance(value, (list, tuple)):
                for item in value:
                    _extract(item, key)
            elif isinstance(value, str):
                text = value.strip()
                if not text:
                    return
                if text.startswith("/") or text.startswith("~/") or key in _REF_PATH_KEYS:
                    if "/" in text or text.startswith("~"):
                        paths.add(_resolve_dir(text, self.home))
                if key in _REF_ID_KEYS:
                    ids.add(text)
                    if ":" in text:
                        ids.add(text.rsplit(":", 1)[-1])
                elif ":" in text:
                    tail = text.rsplit(":", 1)[-1]
                    if len(tail) >= 4:
                        ids.add(tail)
                if "/" in text:
                    base = os.path.basename(text.rstrip("/"))
                    if len(base) >= 4:
                        ids.add(base)

        for row in rows:
            if row["target"]:
                _extract(row["target"], "target")
            for col in ("params", "result"):
                raw = row[col]
                if not raw:
                    continue
                try:
                    parsed = loads(raw)
                except ValueError:
                    continue
                _extract(parsed)
        return paths, ids

    @staticmethod
    def _is_active_op_ref(path: Path, root: Path, active_paths: set[Path], active_ids: set[str]) -> bool:
        if path.name in active_ids or path.stem in active_ids:
            return True
        if not active_paths:
            return False
        resolved = path.resolve(strict=False)
        for ap in active_paths:
            if ap == resolved:
                return True
            if ap in resolved.parents and ap != root and root in ap.parents:
                return True
            if resolved in ap.parents:
                return True
        return False

    def _collect_known_published_videos(self, cfg: dict) -> tuple[set[str], set[str], set[str]]:
        """Collect published episode IDs, video sha256s, and active run IDs from Butler/Bamberg runs."""
        published_ids: set[str] = set()
        published_sha256s: set[str] = set()
        active_run_ids: set[str] = set()
        rules = cfg.get("rules") if isinstance(cfg.get("rules"), dict) else {}

        for cat in ("butler_runs", "bamberg_runs"):
            rule = rules.get(cat)
            if not isinstance(rule, dict) or not rule.get("directory"):
                continue
            root = _resolve_dir(rule["directory"], self.home)
            if not root.is_dir() or root.is_symlink():
                continue
            containers = []
            if cat == "butler_runs":
                nv = root / "news-video"
                if nv.is_dir() and not nv.is_symlink():
                    containers.append(nv)
                containers.append(root)
            else:
                containers.append(root)
            for container in containers:
                try:
                    children = list(container.iterdir())
                except OSError:
                    continue
                for child in children:
                    if child.name.startswith(".") or child.name in ("news-video", "drafts"):
                        continue
                    if child.is_symlink() or not child.is_dir():
                        continue
                    lock_held = _is_lock_held(container / f".{child.name}.lock")
                    pid_alive = _is_pid_file_alive(container / f"{child.name}.render.pid")
                    ok_run, run_data = _read_json_dict(child / "run.json")
                    status = str((run_data or {}).get("status") or "").lower()
                    if lock_held or pid_alive or status in _RUN_ACTIVE_STATUSES:
                        active_run_ids.add(child.name)
                        if run_data and run_data.get("episode_id"):
                            active_run_ids.add(str(run_data["episode_id"]))
                    pub_state, _ = self._inspect_publish_state(child)
                    if pub_state == "published":
                        published_ids.add(child.name)
                        if run_data:
                            if run_data.get("episode_id"):
                                published_ids.add(str(run_data["episode_id"]))
                            if isinstance(run_data.get("sha256"), str) and len(run_data["sha256"]) >= 32:
                                published_sha256s.add(run_data["sha256"].strip().lower())
                        sha_file = child / "render" / "episode.sha256"
                        if sha_file.is_file() and not sha_file.is_symlink():
                            try:
                                token = sha_file.read_text(encoding="utf-8").strip().split()[0].lower()
                                if len(token) >= 32:
                                    published_sha256s.add(token)
                            except (OSError, IndexError):
                                pass
        return published_ids, published_sha256s, active_run_ids

    @staticmethod
    def _inspect_publish_state(run_dir: Path) -> tuple[str, dict | None]:
        """Return ``(state, sample_data)`` where state is 'published', 'pending', 'corrupt', or 'unpublished'."""
        publish_dir = run_dir / "publish"
        if not os.path.lexists(publish_dir):
            return "unpublished", None
        if publish_dir.is_symlink() or not publish_dir.is_dir():
            return "corrupt", None

        published = False
        pending = False
        sample = None
        try:
            entries = sorted(publish_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return "corrupt", None

        for pf in entries:
            if not pf.name.endswith(".json"):
                continue
            ok, data = _read_json_dict(pf)
            if not ok or data is None:
                return "corrupt", None
            status = str(data.get("status") or "").strip().lower()
            if pf.name in ("youtube.json", "telegram.json"):
                if status == "published":
                    published = True
                    sample = sample or data
                elif status in _PUBLISH_PENDING_STATUSES:
                    pending = True
            elif status in _PUBLISH_PENDING_STATUSES:
                pending = True

        if pending:
            return "pending", sample
        if published:
            return "published", sample
        return "unpublished", sample

    # -- category scanners -------------------------------------------------------------

    def _find_prunable_intermediates(self, run_dir: Path, root: Path, pins: set[Path]) -> list[Path]:
        """Return non-symlink, non-owner-marked intermediate build artifacts inside a published run."""
        targets: list[Path] = []
        fixed = [
            run_dir / "assets",
            run_dir / "render" / "scenes",
            run_dir / "render" / "attempts",
            run_dir / "render" / "resume.json",
        ]
        for item in fixed:
            if os.path.lexists(item):
                ok, _ = _check_contained(item, root)
                if ok and not _is_owner_marked(item, root, pins, check_nested=item.is_dir()):
                    targets.append(item)

        render_dir = run_dir / "render"
        if render_dir.is_dir() and not render_dir.is_symlink():
            try:
                for child in sorted(render_dir.iterdir(), key=lambda p: p.name):
                    if child.name.startswith("previous-episode-") and child.name.endswith(".mp4"):
                        pass
                    elif child.name.endswith(".concat.txt"):
                        pass
                    else:
                        continue
                    ok, _ = _check_contained(child, root)
                    if ok and not _is_owner_marked(child, root, pins):
                        targets.append(child)
            except OSError:
                pass
        return targets

    def _scan_runs(
        self,
        category: str,
        rule: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """Scan ``butler_runs`` or ``bamberg_runs``.

        Returns ``(age_candidates, cap_pool, skipped)``.
        ``cap_pool`` contains remaining eligible completed items (younger than retention_days)
        for Butler's 2 GB size-cap phase.
        """
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], [], []
        if root.is_symlink() or not root.is_dir():
            return [], [], [{"path": str(root), "category": category, "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        cutoff_age = retention_days * 86400
        record_kind = "butler_run" if category == "butler_runs" else "bamberg_run"

        age_candidates: list[dict] = []
        cap_pool: list[dict] = []
        skipped: list[dict] = []

        def _scan_drafts(drafts_dir: Path, parent_dir: Path):
            try:
                draft_entries = sorted(drafts_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                skipped.append({"path": str(drafts_dir), "category": category, "reason": "unreadable_dir"})
                return
            for draft in draft_entries:
                if draft.name.startswith("."):
                    continue
                ok, reason = _check_contained(draft, root)
                if not ok:
                    skipped.append({"path": str(draft), "category": category, "reason": reason})
                    continue
                if _is_owner_marked(draft, root, pins, check_nested=draft.is_dir()):
                    skipped.append({"path": str(draft), "category": category, "reason": "owner_marked"})
                    continue
                if _is_lock_held(parent_dir / f".{draft.name}.lock") or _is_lock_held(drafts_dir / f".{draft.name}.lock"):
                    skipped.append({"path": str(draft), "category": category, "reason": "active_lock"})
                    continue
                if _is_pid_file_alive(parent_dir / f"{draft.name}.render.pid"):
                    skipped.append({"path": str(draft), "category": category, "reason": "active_pid"})
                    continue
                if self._is_active_op_ref(draft, root, active_paths, active_ids):
                    skipped.append({"path": str(draft), "category": category, "reason": "active_operation"})
                    continue
                sibling_run = parent_dir / draft.name
                if sibling_run.is_dir() and not sibling_run.is_symlink():
                    ok_sr, sr_data = _read_json_dict(sibling_run / "run.json")
                    if ok_sr and sr_data and str(sr_data.get("status") or "").lower() in _RUN_ACTIVE_STATUSES:
                        skipped.append({"path": str(draft), "category": category, "reason": "active_run"})
                        continue
                draft_ts = None
                if draft.is_dir():
                    ok_dr, dr_data = _read_json_dict(draft / "run.json")
                    if ok_dr and dr_data is not None:
                        if str(dr_data.get("status") or "").lower() in _RUN_ACTIVE_STATUSES:
                            skipped.append({"path": str(draft), "category": category, "reason": "run_in_progress"})
                            continue
                        draft_ts = _run_completed_at(draft, dr_data)
                if draft_ts is None:
                    try:
                        draft_ts = draft.lstat().st_mtime
                    except OSError:
                        skipped.append({"path": str(draft), "category": category, "reason": "stat_failed"})
                        continue
                size = _entry_size(draft)
                action = "delete_dir" if draft.is_dir() else "delete_file"
                item = {
                    "path": str(draft),
                    "category": category,
                    "action": action,
                    "bytes": size,
                    "active_rule": active_rule,
                    "_root": root,
                    "_target": draft,
                    "_parent": parent_dir,
                    "_timestamp": float(draft_ts),
                    "_needs_record": False,
                    "_record_kind": None,
                    "_side_files": [],
                }
                if now - draft_ts >= cutoff_age:
                    item["rule"] = f"{category}:draft:age>{retention_days}d"
                    age_candidates.append(item)
                elif category == "butler_runs":
                    item["rule"] = "butler_runs:size_cap"
                    cap_pool.append(item)

        def _scan_run_dir(run_dir: Path, parent_dir: Path):
            ok, reason = _check_contained(run_dir, root)
            if not ok:
                skipped.append({"path": str(run_dir), "category": category, "reason": reason})
                return
            if _is_owner_marked(run_dir, root, pins, check_nested=True):
                skipped.append({"path": str(run_dir), "category": category, "reason": "owner_marked"})
                return
            if _is_lock_held(parent_dir / f".{run_dir.name}.lock"):
                skipped.append({"path": str(run_dir), "category": category, "reason": "active_lock"})
                return
            if _is_pid_file_alive(parent_dir / f"{run_dir.name}.render.pid"):
                skipped.append({"path": str(run_dir), "category": category, "reason": "active_pid"})
                return
            if self._is_active_op_ref(run_dir, root, active_paths, active_ids):
                skipped.append({"path": str(run_dir), "category": category, "reason": "active_operation"})
                return

            pub_state, pub_sample = self._inspect_publish_state(run_dir)
            if pub_state == "corrupt":
                skipped.append({"path": str(run_dir), "category": category, "reason": "corrupt_publish_metadata"})
                return
            if pub_state == "pending":
                skipped.append({"path": str(run_dir), "category": category, "reason": "publish_in_progress_or_uncertain"})
                return

            ok_run, run_data = _read_json_dict(run_dir / "run.json")
            if not ok_run:
                skipped.append({"path": str(run_dir), "category": category, "reason": "uncertain_run_metadata"})
                return
            has_success = (run_dir / "SUCCESS").is_file() and not (run_dir / "SUCCESS").is_symlink()
            if run_data is not None:
                status = str(run_data.get("status") or "").strip().lower()
                if status in _RUN_ACTIVE_STATUSES:
                    skipped.append({"path": str(run_dir), "category": category, "reason": "run_in_progress"})
                    return
                if status not in _RUN_TERMINAL_STATUSES and not has_success:
                    skipped.append({"path": str(run_dir), "category": category, "reason": "uncertain_eligibility"})
                    return
            elif not has_success:
                skipped.append({"path": str(run_dir), "category": category, "reason": "uncertain_eligibility"})
                return

            completed_at = _run_completed_at(run_dir, run_data, pub_sample)
            expired = (now - completed_at) >= cutoff_age

            if pub_state == "published":
                intermediates = self._find_prunable_intermediates(run_dir, root, pins)
                if not intermediates:
                    skipped.append({"path": str(run_dir), "category": category, "reason": "published_video_protected"})
                    return
                inter_bytes = sum(_entry_size(p) for p in intermediates)
                item = {
                    "path": str(run_dir),
                    "category": category,
                    "action": "prune_intermediates",
                    "bytes": inter_bytes,
                    "active_rule": active_rule,
                    "targets": [str(p) for p in intermediates],
                    "_root": root,
                    "_target": run_dir,
                    "_parent": parent_dir,
                    "_intermediates": intermediates,
                    "_timestamp": float(completed_at),
                    "_needs_record": True,
                    "_record_kind": record_kind,
                    "_side_files": [],
                }
                if expired:
                    item["rule"] = f"{category}:age>{retention_days}d:preserve_published_video"
                    age_candidates.append(item)
                elif category == "butler_runs":
                    item["rule"] = "butler_runs:size_cap:preserve_published_video"
                    cap_pool.append(item)
                return

            # Unpublished completed run: eligible for full deletion after saving reporting record.
            side_files = []
            side_bytes = 0
            for ext in ("log", "pid", "exit"):
                sf = parent_dir / f"{run_dir.name}.render.{ext}"
                if os.path.lexists(sf):
                    sf_ok, _ = _check_contained(sf, root)
                    if sf_ok and not _is_owner_marked(sf, root, pins):
                        side_files.append(sf)
                        side_bytes += _entry_size(sf)
            total_bytes = _entry_size(run_dir) + side_bytes
            item = {
                "path": str(run_dir),
                "category": category,
                "action": "delete_dir",
                "bytes": total_bytes,
                "active_rule": active_rule,
                "_root": root,
                "_target": run_dir,
                "_parent": parent_dir,
                "_timestamp": float(completed_at),
                "_needs_record": True,
                "_record_kind": record_kind,
                "_side_files": side_files,
            }
            if expired:
                item["rule"] = f"{category}:age>{retention_days}d"
                age_candidates.append(item)
            elif category == "butler_runs":
                item["rule"] = "butler_runs:size_cap"
                cap_pool.append(item)

        def _scan_container(container: Path, *, allow_unknown_as_runs: bool):
            try:
                entries = sorted(container.iterdir(), key=lambda p: p.name)
            except OSError:
                skipped.append({"path": str(container), "category": category, "reason": "unreadable_dir"})
                return
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if _is_marker_filename(entry.name):
                    continue
                if entry.name.endswith((".render.log", ".render.pid", ".render.exit")):
                    continue
                ok, reason = _check_contained(entry, root)
                if not ok:
                    skipped.append({"path": str(entry), "category": category, "reason": reason})
                    continue
                if entry.name == "drafts" and entry.is_dir():
                    _scan_drafts(entry, container)
                    continue
                if category == "butler_runs" and container == root and entry.name == "news-video" and entry.is_dir():
                    _scan_container(entry, allow_unknown_as_runs=True)
                    continue
                if entry.is_dir():
                    is_recognized_run = (
                        os.path.lexists(entry / "run.json")
                        or os.path.lexists(entry / "SUCCESS")
                        or os.path.lexists(entry / ".butler-news-video-run.json")
                    )
                    if allow_unknown_as_runs or is_recognized_run:
                        _scan_run_dir(entry, container)
                    else:
                        skipped.append({"path": str(entry), "category": category, "reason": "uncertain_eligibility"})
                else:
                    skipped.append({"path": str(entry), "category": category, "reason": "uncertain_eligibility"})

        _scan_container(root, allow_unknown_as_runs=(category == "bamberg_runs"))
        return age_candidates, cap_pool, skipped

    def _scan_dispatches(
        self,
        rule: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict]]:
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], []
        if root.is_symlink() or not root.is_dir():
            return [], [{"path": str(root), "category": "dispatches", "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        cutoff_age = retention_days * 86400
        candidates: list[dict] = []
        skipped: list[dict] = []

        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            return [], [{"path": str(root), "category": "dispatches", "reason": "unreadable_dir"}]

        for entry in entries:
            if entry.name.startswith(".") or _is_marker_filename(entry.name):
                continue
            ok, reason = _check_contained(entry, root)
            if not ok:
                skipped.append({"path": str(entry), "category": "dispatches", "reason": reason})
                continue
            if not entry.is_dir():
                skipped.append({"path": str(entry), "category": "dispatches", "reason": "uncertain_eligibility"})
                continue
            if _is_owner_marked(entry, root, pins, check_nested=True):
                skipped.append({"path": str(entry), "category": "dispatches", "reason": "owner_marked"})
                continue
            if self._is_active_op_ref(entry, root, active_paths, active_ids):
                skipped.append({"path": str(entry), "category": "dispatches", "reason": "active_operation"})
                continue

            ok_meta, meta = _read_json_dict(entry / "meta.json")
            if not ok_meta or meta is None:
                skipped.append({"path": str(entry), "category": "dispatches", "reason": "uncertain_dispatch_metadata"})
                continue
            status = str(meta.get("status") or "").strip().lower()
            if not status or status in _DISPATCH_ACTIVE_STATUSES:
                skipped.append({"path": str(entry), "category": "dispatches", "reason": "dispatch_running"})
                continue
            if status not in _DISPATCH_TERMINAL_STATUSES:
                skipped.append({"path": str(entry), "category": "dispatches", "reason": "uncertain_dispatch_status"})
                continue
            if _is_pid_alive(meta.get("monitor_pid")) or _is_pid_alive(meta.get("pid")):
                skipped.append({"path": str(entry), "category": "dispatches", "reason": "active_pid"})
                continue

            ok_res, result = _read_json_dict(entry / "result.json")
            if not ok_res:
                skipped.append({"path": str(entry), "category": "dispatches", "reason": "uncertain_dispatch_metadata"})
                continue

            completed_at = _dispatch_completed_at(entry, meta, result or {})
            if now - completed_at >= cutoff_age:
                candidates.append({
                    "path": str(entry),
                    "category": "dispatches",
                    "action": "delete_dir",
                    "bytes": _entry_size(entry),
                    "rule": f"dispatches:age>{retention_days}d",
                    "active_rule": active_rule,
                    "_root": root,
                    "_target": entry,
                    "_timestamp": float(completed_at),
                    "_needs_record": True,
                    "_record_kind": "dispatch",
                })
        return candidates, skipped

    def _scan_media(
        self,
        rule: dict,
        cfg: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict]]:
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], []
        if root.is_symlink() or not root.is_dir():
            return [], [{"path": str(root), "category": "media", "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        cutoff_age = retention_days * 86400
        published_ids, published_sha256s, active_run_ids = self._collect_known_published_videos(cfg)
        candidates: list[dict] = []
        skipped: list[dict] = []

        def _sidecar_publish_state(file_path: Path) -> str:
            """Check sibling ``<file>.youtube.json`` / ``<stem>.youtube.json`` (and telegram)."""
            sidecars = [
                file_path.parent / f"{file_path.name}.youtube.json",
                file_path.parent / f"{file_path.name}.telegram.json",
                file_path.parent / f"{file_path.stem}.youtube.json",
                file_path.parent / f"{file_path.stem}.telegram.json",
            ]
            seen = set()
            for sc in sidecars:
                if sc in seen or sc == file_path:
                    continue
                seen.add(sc)
                if not os.path.lexists(sc):
                    continue
                ok, data = _read_json_dict(sc)
                if not ok or data is None:
                    return "corrupt"
                st = str(data.get("status") or "").strip().lower()
                if st == "published":
                    return "published"
                if st in _PUBLISH_PENDING_STATUSES:
                    return "pending"
            return "none"

        def _is_protected_sidecar(file_path: Path) -> bool:
            if not (file_path.name.endswith(".youtube.json") or file_path.name.endswith(".telegram.json")):
                return False
            ok, data = _read_json_dict(file_path)
            if not ok or data is None:
                return True
            st = str(data.get("status") or "").strip().lower()
            return st == "published" or st in _PUBLISH_PENDING_STATUSES

        def _scan_media_file(file_path: Path):
            if file_path.name.startswith(".") or _is_marker_filename(file_path.name):
                return
            ok, reason = _check_contained(file_path, root)
            if not ok:
                skipped.append({"path": str(file_path), "category": "media", "reason": reason})
                return
            if _is_owner_marked(file_path, root, pins):
                skipped.append({"path": str(file_path), "category": "media", "reason": "owner_marked"})
                return
            if self._is_active_op_ref(file_path, root, active_paths, active_ids):
                skipped.append({"path": str(file_path), "category": "media", "reason": "active_operation"})
                return
            if _is_protected_sidecar(file_path):
                skipped.append({"path": str(file_path), "category": "media", "reason": "published_video_protected"})
                return
            sc_state = _sidecar_publish_state(file_path)
            if sc_state == "corrupt":
                skipped.append({"path": str(file_path), "category": "media", "reason": "corrupt_publish_metadata"})
                return
            if sc_state == "published":
                skipped.append({"path": str(file_path), "category": "media", "reason": "published_video_protected"})
                return
            if sc_state == "pending":
                skipped.append({"path": str(file_path), "category": "media", "reason": "pending_publish"})
                return

            try:
                st = file_path.lstat()
            except OSError:
                skipped.append({"path": str(file_path), "category": "media", "reason": "stat_failed"})
                return
            if now - st.st_mtime < cutoff_age:
                return

            if file_path.suffix.lower() in _VIDEO_EXTENSIONS:
                rel_parts = file_path.relative_to(root).parts
                if rel_parts and rel_parts[0] == "butler-news":
                    skipped.append({"path": str(file_path), "category": "media", "reason": "published_video_protected"})
                    return
                if file_path.stem in published_ids or file_path.parent.name in published_ids:
                    skipped.append({"path": str(file_path), "category": "media", "reason": "published_video_protected"})
                    return
                if published_sha256s:
                    digest = _sha256_file(file_path)
                    if digest and digest in published_sha256s:
                        skipped.append({"path": str(file_path), "category": "media", "reason": "published_video_protected"})
                        return

            candidates.append({
                "path": str(file_path),
                "category": "media",
                "action": "delete_file",
                "bytes": st.st_size,
                "rule": f"media:age>{retention_days}d",
                "active_rule": active_rule,
                "_root": root,
                "_target": file_path,
                "_timestamp": float(st.st_mtime),
            })

        def _scan_media_news_video(nv_dir: Path):
            try:
                entries = sorted(nv_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                return
            for entry in entries:
                if entry.name.startswith(".") or _is_marker_filename(entry.name):
                    continue
                ok, reason = _check_contained(entry, root)
                if not ok:
                    skipped.append({"path": str(entry), "category": "media", "reason": reason})
                    continue
                if not entry.is_dir():
                    _scan_media_file(entry)
                    continue
                if _is_owner_marked(entry, root, pins, check_nested=True):
                    skipped.append({"path": str(entry), "category": "media", "reason": "owner_marked"})
                    continue
                if _is_lock_held(nv_dir / f".{entry.name}.lock"):
                    skipped.append({"path": str(entry), "category": "media", "reason": "active_lock"})
                    continue
                if entry.name in active_run_ids or self._is_active_op_ref(entry, root, active_paths, active_ids):
                    skipped.append({"path": str(entry), "category": "media", "reason": "active_run"})
                    continue
                pub_state, _ = self._inspect_publish_state(entry)
                if pub_state == "corrupt":
                    skipped.append({"path": str(entry), "category": "media", "reason": "corrupt_publish_metadata"})
                    continue
                if pub_state == "published" or entry.name in published_ids:
                    skipped.append({"path": str(entry), "category": "media", "reason": "published_video_protected"})
                    continue
                if pub_state == "pending":
                    skipped.append({"path": str(entry), "category": "media", "reason": "pending_publish"})
                    continue
                ok_run, run_data = _read_json_dict(entry / "run.json")
                if not ok_run:
                    skipped.append({"path": str(entry), "category": "media", "reason": "uncertain_run_metadata"})
                    continue
                if run_data and str(run_data.get("status") or "").lower() in _RUN_ACTIVE_STATUSES:
                    skipped.append({"path": str(entry), "category": "media", "reason": "pending_publish"})
                    continue
                try:
                    mtime = entry.lstat().st_mtime
                except OSError:
                    continue
                if now - mtime >= cutoff_age:
                    candidates.append({
                        "path": str(entry),
                        "category": "media",
                        "action": "delete_dir",
                        "bytes": _entry_size(entry),
                        "rule": f"media:age>{retention_days}d",
                        "active_rule": active_rule,
                        "_root": root,
                        "_target": entry,
                        "_timestamp": float(mtime),
                    })

        def _walk_media_dir(directory: Path):
            try:
                entries = sorted(directory.iterdir(), key=lambda p: p.name)
            except OSError:
                return
            for entry in entries:
                if entry.name.startswith(".") or _is_marker_filename(entry.name):
                    continue
                ok, reason = _check_contained(entry, root)
                if not ok:
                    skipped.append({"path": str(entry), "category": "media", "reason": reason})
                    continue
                if entry.is_dir():
                    if directory == root and entry.name == "news-video":
                        _scan_media_news_video(entry)
                    elif _is_owner_marked(entry, root, pins):
                        skipped.append({"path": str(entry), "category": "media", "reason": "owner_marked"})
                    else:
                        _walk_media_dir(entry)
                else:
                    _scan_media_file(entry)

        _walk_media_dir(root)
        return candidates, skipped

    def _scan_release_backups(
        self,
        rule: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict]]:
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], []
        if root.is_symlink() or not root.is_dir():
            return [], [{"path": str(root), "category": "release_backups", "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        keep_latest = int(rule.get("keep_latest") if rule.get("keep_latest") is not None else 5)
        cutoff_age = retention_days * 86400
        candidates: list[dict] = []
        skipped: list[dict] = []
        dirs: list[tuple[float, str, Path]] = []

        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            return [], [{"path": str(root), "category": "release_backups", "reason": "unreadable_dir"}]

        for entry in entries:
            if entry.name.startswith(".") or _is_marker_filename(entry.name):
                continue
            ok, reason = _check_contained(entry, root)
            if not ok:
                skipped.append({"path": str(entry), "category": "release_backups", "reason": reason})
                continue
            if not entry.is_dir():
                skipped.append({"path": str(entry), "category": "release_backups", "reason": "uncertain_eligibility"})
                continue
            try:
                mtime = entry.lstat().st_mtime
            except OSError:
                skipped.append({"path": str(entry), "category": "release_backups", "reason": "stat_failed"})
                continue
            dirs.append((mtime, entry.name, entry))

        dirs.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for idx, (mtime, _name, entry) in enumerate(dirs):
            expired = (now - mtime) >= cutoff_age
            if idx < keep_latest:
                if expired:
                    skipped.append({"path": str(entry), "category": "release_backups", "reason": "keep_latest_protected"})
                continue
            if _is_owner_marked(entry, root, pins, check_nested=True):
                skipped.append({"path": str(entry), "category": "release_backups", "reason": "owner_marked"})
                continue
            if self._is_active_op_ref(entry, root, active_paths, active_ids):
                skipped.append({"path": str(entry), "category": "release_backups", "reason": "active_operation"})
                continue
            if expired:
                candidates.append({
                    "path": str(entry),
                    "category": "release_backups",
                    "action": "delete_dir",
                    "bytes": _entry_size(entry),
                    "rule": f"release_backups:age>{retention_days}d:keep_latest={keep_latest}",
                    "active_rule": active_rule,
                    "_root": root,
                    "_target": entry,
                    "_timestamp": float(mtime),
                })
        return candidates, skipped

    def _scan_tmp(
        self,
        rule: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict]]:
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], []
        if root.is_symlink() or not root.is_dir():
            return [], [{"path": str(root), "category": "tmp", "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        cutoff_age = retention_days * 86400
        candidates: list[dict] = []
        skipped: list[dict] = []

        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            return [], [{"path": str(root), "category": "tmp", "reason": "unreadable_dir"}]

        for entry in entries:
            if _is_marker_filename(entry.name) or entry.name == ".DS_Store":
                continue
            ok, reason = _check_contained(entry, root)
            if not ok:
                skipped.append({"path": str(entry), "category": "tmp", "reason": reason})
                continue
            if _is_owner_marked(entry, root, pins, check_nested=entry.is_dir()):
                skipped.append({"path": str(entry), "category": "tmp", "reason": "owner_marked"})
                continue
            if entry.name.endswith(".lock") and _is_lock_held(entry):
                skipped.append({"path": str(entry), "category": "tmp", "reason": "active_lock"})
                continue
            if self._is_active_op_ref(entry, root, active_paths, active_ids):
                skipped.append({"path": str(entry), "category": "tmp", "reason": "active_operation"})
                continue
            try:
                mtime = entry.lstat().st_mtime
            except OSError:
                skipped.append({"path": str(entry), "category": "tmp", "reason": "stat_failed"})
                continue
            if now - mtime >= cutoff_age:
                candidates.append({
                    "path": str(entry),
                    "category": "tmp",
                    "action": "delete_dir" if entry.is_dir() else "delete_file",
                    "bytes": _entry_size(entry),
                    "rule": f"tmp:age>{retention_days}d",
                    "active_rule": active_rule,
                    "_root": root,
                    "_target": entry,
                    "_timestamp": float(mtime),
                })
        return candidates, skipped

    def _scan_config_backups(
        self,
        rule: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict]]:
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], []
        if root.is_symlink() or not root.is_dir():
            return [], [{"path": str(root), "category": "config_backups", "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        keep_latest = int(rule.get("keep_latest") if rule.get("keep_latest") is not None else 5)
        cutoff_age = retention_days * 86400
        candidates: list[dict] = []
        skipped: list[dict] = []
        matched: list[tuple[float, str, Path]] = []

        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            return [], [{"path": str(root), "category": "config_backups", "reason": "unreadable_dir"}]

        for entry in entries:
            if entry.name in ("openclaw.json", "openclaw.json.last-good"):
                continue
            if _is_marker_filename(entry.name):
                continue
            if not _CONFIG_BACKUP_RE.match(entry.name):
                continue
            ok, reason = _check_contained(entry, root)
            if not ok:
                skipped.append({"path": str(entry), "category": "config_backups", "reason": reason})
                continue
            if not entry.is_file():
                continue
            try:
                mtime = entry.lstat().st_mtime
            except OSError:
                skipped.append({"path": str(entry), "category": "config_backups", "reason": "stat_failed"})
                continue
            matched.append((mtime, entry.name, entry))

        matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for idx, (mtime, _name, entry) in enumerate(matched):
            expired = (now - mtime) >= cutoff_age
            if idx < keep_latest:
                if expired:
                    skipped.append({"path": str(entry), "category": "config_backups", "reason": "keep_latest_protected"})
                continue
            if _is_owner_marked(entry, root, pins):
                skipped.append({"path": str(entry), "category": "config_backups", "reason": "owner_marked"})
                continue
            if self._is_active_op_ref(entry, root, active_paths, active_ids):
                skipped.append({"path": str(entry), "category": "config_backups", "reason": "active_operation"})
                continue
            if expired:
                candidates.append({
                    "path": str(entry),
                    "category": "config_backups",
                    "action": "delete_file",
                    "bytes": _entry_size(entry),
                    "rule": f"config_backups:age>{retention_days}d:keep_latest={keep_latest}",
                    "active_rule": active_rule,
                    "_root": root,
                    "_target": entry,
                    "_timestamp": float(mtime),
                })
        return candidates, skipped

    def _load_active_sessions(self, sessions_root: Path, rule: dict) -> tuple[bool, bool, set[str]]:
        """Return ``(state_available, state_error, active_session_ids)``."""
        active_ids: set[str] = set()
        state_available = False
        state_error = False

        if rule.get("agent_db"):
            db_path = _resolve_dir(rule["agent_db"], self.home)
        elif self.butler_agent_db is not None:
            db_path = self.butler_agent_db
        else:
            db_path = self.home / ".openclaw/agents/butler/agent/openclaw-agent.sqlite"

        if os.path.lexists(db_path):
            if db_path.is_symlink() or not db_path.is_file():
                state_error = True
            else:
                try:
                    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
                    try:
                        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                        if "session_nodes" in tables:
                            cols = {r[1] for r in con.execute("PRAGMA table_info(session_nodes)").fetchall()}
                            id_col = "current_session_id" if "current_session_id" in cols else ("session_id" if "session_id" in cols else None)
                            if id_col:
                                key_col = "session_key" if "session_key" in cols else None
                                where_parts = []
                                if "archived_at" in cols:
                                    where_parts.append("archived_at IS NULL")
                                if "status" in cols:
                                    where_parts.append("(status IS NULL OR LOWER(status) IN ('active', 'running', 'open'))")
                                where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
                                sel_cols = f"{id_col}, {key_col}" if key_col else id_col
                                for row in con.execute(f"SELECT {sel_cols} FROM session_nodes{where_sql}").fetchall():
                                    if row[0]:
                                        active_ids.add(str(row[0]))
                                    if key_col and row[1]:
                                        active_ids.add(str(row[1]))
                                state_available = True
                        if "session_windows" in tables:
                            cols = {r[1] for r in con.execute("PRAGMA table_info(session_windows)").fetchall()}
                            if "session_id" in cols:
                                where_parts = []
                                if "ended_at" in cols:
                                    where_parts.append("ended_at IS NULL")
                                if "status" in cols:
                                    where_parts.append("LOWER(status) IN ('active', 'running', 'open')")
                                where_sql = (" WHERE " + " OR ".join(where_parts)) if where_parts else ""
                                key_col = "session_key" if "session_key" in cols else None
                                sel_cols = f"session_id, {key_col}" if key_col else "session_id"
                                for row in con.execute(f"SELECT {sel_cols} FROM session_windows{where_sql}").fetchall():
                                    if row[0]:
                                        active_ids.add(str(row[0]))
                                    if key_col and row[1]:
                                        active_ids.add(str(row[1]))
                                state_available = True
                    finally:
                        con.close()
                except sqlite3.Error:
                    state_error = True

        sessions_json = sessions_root / "sessions.json"
        if os.path.lexists(sessions_json):
            if sessions_json.is_symlink():
                state_error = True
            else:
                try:
                    raw = json.loads(sessions_json.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        entries = raw.get("sessions") if isinstance(raw.get("sessions"), list) else list(raw.values())
                        for item in entries:
                            if isinstance(item, dict):
                                st = str(item.get("status") or "").lower()
                                if st in ("archived", "closed", "ended", "deleted", "inactive"):
                                    continue
                                for k in ("sessionId", "session_id", "current_session_id", "id"):
                                    if item.get(k):
                                        active_ids.add(str(item[k]))
                            elif isinstance(item, str) and item:
                                active_ids.add(item)
                        for k, v in raw.items():
                            if isinstance(v, dict) and str(v.get("status") or "").lower() not in ("archived", "closed", "ended", "deleted", "inactive"):
                                active_ids.add(str(k))
                        state_available = True
                    elif isinstance(raw, list):
                        for item in raw:
                            if isinstance(item, dict):
                                st = str(item.get("status") or "").lower()
                                if st not in ("archived", "closed", "ended", "deleted", "inactive"):
                                    for k in ("sessionId", "session_id", "id"):
                                        if item.get(k):
                                            active_ids.add(str(item[k]))
                            elif isinstance(item, str) and item:
                                active_ids.add(item)
                        state_available = True
                    else:
                        state_error = True
                except (OSError, ValueError, UnicodeDecodeError):
                    state_error = True

        return state_available, state_error, active_ids

    @staticmethod
    def _is_explicitly_inactive_session_file(name: str) -> bool:
        if any(name.endswith(sfx) for sfx in _SESSION_INACTIVE_SUFFIXES):
            return True
        if ".jsonl.deleted" in name or ".jsonl.reset" in name:
            return True
        return False

    def _scan_butler_sessions(
        self,
        rule: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict]]:
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], []
        if root.is_symlink() or not root.is_dir():
            return [], [{"path": str(root), "category": "butler_sessions", "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        cutoff_age = retention_days * 86400
        state_available, state_error, active_session_ids = self._load_active_sessions(root, rule)
        candidates: list[dict] = []
        skipped: list[dict] = []

        def _check_session_file(entry: Path, *, in_cold: bool):
            if entry.name in ("sessions.json", ".DS_Store") or _is_marker_filename(entry.name):
                return
            ok, reason = _check_contained(entry, root)
            if not ok:
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": reason})
                return
            if not entry.is_file():
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "uncertain_session_state"})
                return
            if _is_owner_marked(entry, root, pins):
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "owner_marked"})
                return
            if entry.name.endswith(".lock") and _is_lock_held(entry):
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "active_lock"})
                return
            if self._is_active_op_ref(entry, root, active_paths, active_ids):
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "active_operation"})
                return

            session_id = entry.name.split(".", 1)[0]
            if session_id in active_session_ids:
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "active_session"})
                return

            explicitly_inactive = in_cold or self._is_explicitly_inactive_session_file(entry.name)
            if not explicitly_inactive:
                if entry.name.endswith(".jsonl"):
                    if state_error or not state_available:
                        skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "uncertain_session_state"})
                        return
                else:
                    skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "uncertain_session_state"})
                    return
            elif state_error and entry.name.endswith(".trajectory-path.json"):
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "uncertain_session_state"})
                return

            try:
                st = entry.lstat()
            except OSError:
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "stat_failed"})
                return
            if now - st.st_mtime >= cutoff_age:
                candidates.append({
                    "path": str(entry),
                    "category": "butler_sessions",
                    "action": "delete_file",
                    "bytes": st.st_size,
                    "rule": f"butler_sessions:inactive:age>{retention_days}d",
                    "active_rule": active_rule,
                    "_root": root,
                    "_target": entry,
                    "_timestamp": float(st.st_mtime),
                })

        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            return [], [{"path": str(root), "category": "butler_sessions", "reason": "unreadable_dir"}]

        for entry in entries:
            if entry.name in ("sessions.json", ".DS_Store") or _is_marker_filename(entry.name):
                continue
            ok, reason = _check_contained(entry, root)
            if not ok:
                skipped.append({"path": str(entry), "category": "butler_sessions", "reason": reason})
                continue
            if entry.is_dir():
                if entry.name == "cold":
                    if _is_owner_marked(entry, root, pins):
                        skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "owner_marked"})
                        continue
                    try:
                        for child in sorted(entry.iterdir(), key=lambda p: p.name):
                            _check_session_file(child, in_cold=True)
                    except OSError:
                        skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "unreadable_dir"})
                else:
                    skipped.append({"path": str(entry), "category": "butler_sessions", "reason": "uncertain_session_state"})
            else:
                _check_session_file(entry, in_cold=False)

        return candidates, skipped

    def _scan_cli_images(
        self,
        rule: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict]]:
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], []
        if root.is_symlink() or not root.is_dir():
            return [], [{"path": str(root), "category": "cli_images", "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        cutoff_age = retention_days * 86400
        candidates: list[dict] = []
        skipped: list[dict] = []

        def _walk(cur: Path):
            try:
                entries = sorted(cur.iterdir(), key=lambda p: p.name)
            except OSError:
                skipped.append({"path": str(cur), "category": "cli_images", "reason": "unreadable_dir"})
                return
            for entry in entries:
                if entry.name == ".DS_Store" or _is_marker_filename(entry.name):
                    continue
                ok, reason = _check_contained(entry, root)
                if not ok:
                    skipped.append({"path": str(entry), "category": "cli_images", "reason": reason})
                    continue
                if entry.is_dir():
                    if _is_owner_marked(entry, root, pins):
                        skipped.append({"path": str(entry), "category": "cli_images", "reason": "owner_marked"})
                    else:
                        _walk(entry)
                    continue
                if _is_owner_marked(entry, root, pins):
                    skipped.append({"path": str(entry), "category": "cli_images", "reason": "owner_marked"})
                    continue
                if self._is_active_op_ref(entry, root, active_paths, active_ids):
                    skipped.append({"path": str(entry), "category": "cli_images", "reason": "active_operation"})
                    continue
                try:
                    st = entry.lstat()
                except OSError:
                    skipped.append({"path": str(entry), "category": "cli_images", "reason": "stat_failed"})
                    continue
                if now - st.st_mtime >= cutoff_age:
                    candidates.append({
                        "path": str(entry),
                        "category": "cli_images",
                        "action": "delete_file",
                        "bytes": st.st_size,
                        "rule": f"cli_images:age>{retention_days}d",
                        "active_rule": active_rule,
                        "_root": root,
                        "_target": entry,
                        "_timestamp": float(st.st_mtime),
                    })

        _walk(root)
        return candidates, skipped

    def _dead_letter_closure(self, record_id: str) -> tuple[bool, float | None, str | None]:
        """Determine whether a delivery dead-letter record has a durable closure and return ``(closed, closed_at, disposition)``."""
        row = self.store.one(
            "SELECT disposition, closed_at FROM dead_letter_closures WHERE record_id=?",
            (record_id,),
        )
        if row is not None:
            disp = str(row["disposition"] or "").strip()
            if disp.lower() not in ("", "open", "uncertain", "pending"):
                return True, float(row["closed_at"]), disp
            return False, None, None

        deliv = self.store.one(
            "SELECT state, operation, updated_at FROM deliveries WHERE idempotency_key=?",
            (f"gateway:{record_id}",),
        )
        if deliv is None:
            return False, None, None
        state = str(deliv["state"] or "").strip().lower()
        if state not in _DELIVERY_FINAL_STATES:
            return False, None, None
        op_id = deliv["operation"]
        if op_id:
            op_row = self.store.one("SELECT state FROM operations WHERE id=?", (op_id,))
            if op_row is not None and op_row["state"] in ACTIVE_OPERATION_STATES:
                return False, None, None
        return True, float(deliv["updated_at"]), state

    def _scan_delivery_dead_letters(
        self,
        rule: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict]]:
        root = _resolve_dir(rule["directory"], self.home)
        if not root.exists():
            return [], []
        if root.is_symlink() or not root.is_dir():
            return [], [{"path": str(root), "category": "delivery_dead_letters", "reason": "invalid_root"}]

        retention_days = int(rule["retention_days"])
        cutoff_age = retention_days * 86400
        candidates: list[dict] = []
        skipped: list[dict] = []

        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            return [], [{"path": str(root), "category": "delivery_dead_letters", "reason": "unreadable_dir"}]

        for entry in entries:
            if entry.name == ".DS_Store" or _is_marker_filename(entry.name):
                continue
            if not (entry.name.endswith(".json") or entry.name.endswith(".json.migrated")):
                continue
            ok, reason = _check_contained(entry, root)
            if not ok:
                skipped.append({"path": str(entry), "category": "delivery_dead_letters", "reason": reason})
                continue
            if not entry.is_file():
                skipped.append({"path": str(entry), "category": "delivery_dead_letters", "reason": "uncertain_eligibility"})
                continue
            if _is_owner_marked(entry, root, pins):
                skipped.append({"path": str(entry), "category": "delivery_dead_letters", "reason": "owner_marked"})
                continue

            stem = entry.name
            if stem.endswith(".migrated"):
                stem = stem[: -len(".migrated")]
            if stem.endswith(".json"):
                stem = stem[: -len(".json")]

            ok_json, data = _read_json_dict(entry)
            record_id = str(data["id"]).strip() if (ok_json and data and data.get("id")) else stem

            if self._is_active_op_ref(entry, root, active_paths, active_ids) or record_id in active_ids:
                skipped.append({"path": str(entry), "category": "delivery_dead_letters", "reason": "active_operation"})
                continue

            closed, closed_at, disposition = self._dead_letter_closure(record_id)
            if not closed and record_id != stem:
                closed, closed_at, disposition = self._dead_letter_closure(stem)
            if not closed or closed_at is None:
                skipped.append({"path": str(entry), "category": "delivery_dead_letters", "reason": "open_or_uncertain_dead_letter"})
                continue

            # Retention is measured strictly from closed_at, NEVER file mtime.
            if now - closed_at >= cutoff_age:
                candidates.append({
                    "path": str(entry),
                    "category": "delivery_dead_letters",
                    "action": "delete_file",
                    "bytes": _entry_size(entry),
                    "rule": f"delivery_dead_letters:closed({disposition})>{retention_days}d",
                    "active_rule": active_rule,
                    "_root": root,
                    "_target": entry,
                    "_timestamp": float(closed_at),
                })
        return candidates, skipped

    # -- execution primitives ----------------------------------------------------------

    def _copy_episode_history(self, run_dir: Path, parent_dir: Path, root: Path):
        src = run_dir / "episode.json"
        if not src.is_file() or src.is_symlink():
            return
        hist_dir = parent_dir / ".coverage-history"
        if hist_dir.is_symlink():
            return
        dst = hist_dir / f"{run_dir.name}.json"
        if os.path.lexists(dst):
            return
        ok_parent, _ = _check_contained(parent_dir, root) if parent_dir != root else (True, None)
        if not ok_parent:
            return
        try:
            hist_dir.mkdir(exist_ok=True)
            tmp = hist_dir / f".{run_dir.name}.json.tmp"
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        except OSError:
            pass

    def _execute_candidate(self, item: dict) -> tuple[bool, int, str | None, str | None]:
        """Execute one candidate.

        Returns ``(ok, freed_bytes, failure_reason, error_text)``.
        """
        root: Path = item["_root"]
        target: Path = item["_target"]
        action: str = item["action"]

        # Durable reporting record prerequisite BEFORE any deletion/pruning of runs or dispatches (DEC-003).
        if item.get("_needs_record"):
            rec_kind = item.get("_record_kind")
            if rec_kind == "dispatch":
                record = extract_dispatch_record(target)
            else:
                record = extract_run_record(target, rec_kind)
            if record is None:
                return False, 0, "reporting_record_write_failed", "unable to extract durable reporting record"
            try:
                self.record_saver(record)
            except Exception as exc:
                return False, 0, "reporting_record_write_failed", mask_text(f"{type(exc).__name__}: {exc}")

        try:
            if action == "prune_intermediates":
                freed = 0
                for sub in item.get("_intermediates") or []:
                    if not os.path.lexists(sub):
                        continue
                    if sub.is_symlink():
                        continue
                    if sub.is_dir():
                        freed += _safe_rmtree(sub, root)
                    else:
                        freed += _safe_unlink(sub, root)
                return True, freed, None, None

            if action == "delete_dir":
                if item.get("_record_kind") in ("butler_run", "bamberg_run") and item.get("_parent") is not None:
                    self._copy_episode_history(target, item["_parent"], root)
                freed = _safe_rmtree(target, root)
                for sf in item.get("_side_files") or []:
                    if os.path.lexists(sf) and not sf.is_symlink():
                        try:
                            freed += _safe_unlink(sf, root)
                        except OSError:
                            pass
                return True, freed, None, None

            if action == "delete_file":
                freed = _safe_unlink(target, root)
                return True, freed, None, None

            return False, 0, "unknown_action", f"unsupported action: {action}"
        except Exception as exc:
            return False, 0, "delete_failed", mask_text(f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _public_candidate(item: dict) -> dict:
        out = {
            "path": item["path"],
            "category": item["category"],
            "action": item["action"],
            "bytes": int(item["bytes"]),
            "rule": item["rule"],
            "active_rule": bool(item.get("active_rule")),
        }
        if "targets" in item:
            out["targets"] = list(item["targets"])
        return out

    @staticmethod
    def _explain_cap_miss(
        remaining_bytes: int,
        cap_bytes: int,
        skipped: list[dict],
        failed: list[dict],
        inactive_reason: str | None = None,
        preserved_published: int = 0,
    ) -> str:
        if inactive_reason:
            return (
                f"butler_runs remains at {_human_bytes(remaining_bytes)} "
                f"(cap {_human_bytes(cap_bytes)}) because butler_runs rule is inactive ({inactive_reason})"
            )
        labels = {
            "published_video_protected": "protected published videos",
            "owner_marked": "owner-marked items",
            "active_lock": "active locked runs",
            "active_pid": "active rendering runs",
            "active_operation": "runs referenced by active operations",
            "run_in_progress": "in-progress runs",
            "active_run": "active drafts/runs",
            "uncertain_eligibility": "items of uncertain eligibility",
            "uncertain_run_metadata": "runs with corrupt/uncertain metadata",
            "corrupt_publish_metadata": "runs with corrupt publish metadata",
            "publish_in_progress_or_uncertain": "runs with pending/uncertain publish",
            "reporting_record_write_failed": "runs deferred due to reporting record write failure",
            "symlink_outside_root": "symlinks outside approved root",
            "symlink_skipped": "skipped symlinks",
            "delete_failed": "deletion errors",
        }
        counts: dict[str, int] = {}
        if preserved_published > 0:
            counts["protected published videos"] = preserved_published
        for entry in list(skipped) + list(failed):
            if entry.get("category") != "butler_runs":
                continue
            r = str(entry.get("reason") or "protected")
            label = labels.get(r, r)
            counts[label] = counts.get(label, 0) + 1
        if counts:
            detail = ", ".join(f"{label} ({cnt})" for label, cnt in sorted(counts.items()))
        else:
            detail = "protected or non-eligible data remaining in butler_runs"
        return (
            f"butler_runs remains at {_human_bytes(remaining_bytes)} "
            f"(cap {_human_bytes(cap_bytes)}) after exhausting eligible candidates; "
            f"remaining space held by: {detail}"
        )

    # -- public dry_run, run, maybe_run ------------------------------------------------

    def _select_categories(self, categories) -> list[str]:
        if categories is None:
            return list(CATEGORIES)
        selected = []
        for cat in categories:
            if cat not in CATEGORIES:
                raise ValueError(f"unknown retention category: {cat}")
            if cat not in selected:
                selected.append(cat)
        return selected

    def _scan_category(
        self,
        category: str,
        rule: dict,
        cfg: dict,
        *,
        now: float,
        pins: set[Path],
        active_paths: set[Path],
        active_ids: set[str],
        active_rule: bool,
    ) -> tuple[list[dict], list[dict], list[dict]]:
        if category in ("butler_runs", "bamberg_runs"):
            return self._scan_runs(
                category, rule, now=now, pins=pins,
                active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
        if category == "dispatches":
            cands, sk = self._scan_dispatches(
                rule, now=now, pins=pins, active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
            return cands, [], sk
        if category == "media":
            cands, sk = self._scan_media(
                rule, cfg, now=now, pins=pins, active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
            return cands, [], sk
        if category == "release_backups":
            cands, sk = self._scan_release_backups(
                rule, now=now, pins=pins, active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
            return cands, [], sk
        if category == "tmp":
            cands, sk = self._scan_tmp(
                rule, now=now, pins=pins, active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
            return cands, [], sk
        if category == "config_backups":
            cands, sk = self._scan_config_backups(
                rule, now=now, pins=pins, active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
            return cands, [], sk
        if category == "butler_sessions":
            cands, sk = self._scan_butler_sessions(
                rule, now=now, pins=pins, active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
            return cands, [], sk
        if category == "cli_images":
            cands, sk = self._scan_cli_images(
                rule, now=now, pins=pins, active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
            return cands, [], sk
        if category == "delivery_dead_letters":
            cands, sk = self._scan_delivery_dead_letters(
                rule, now=now, pins=pins, active_paths=active_paths, active_ids=active_ids, active_rule=active_rule,
            )
            return cands, [], sk
        raise ValueError(f"unknown category: {category}")

    def dry_run(self, categories=None, include_inactive: bool = True) -> dict:
        """Preview eligible candidates across categories without deleting anything."""
        scenario_enabled, cfg = self._get_config()
        rules = cfg.get("rules") if isinstance(cfg.get("rules"), dict) else {}
        selected = self._select_categories(categories)
        now = float(self.clock())
        pins = self._load_pins()
        active_paths, active_ids = self._load_active_operation_refs()
        cap_bytes = self._effective_cap_bytes(cfg)

        candidates: list[dict] = []
        skipped: list[dict] = []
        inactive_categories: list[str] = []
        inactive_reasons: dict[str, str] = {}

        butler_cap_pool: list[dict] = []
        butler_current_bytes = 0
        butler_age_freed = 0
        butler_rule = rules.get("butler_runs")
        butler_complete, _ = is_rule_complete("butler_runs", butler_rule)
        butler_active, butler_inactive_reason = is_rule_active("butler_runs", butler_rule, scenario_enabled)
        if butler_complete:
            br_root = _resolve_dir(butler_rule["directory"], self.home)
            if br_root.is_dir() and not br_root.is_symlink():
                butler_current_bytes = _entry_size(br_root)

        for cat in selected:
            rule = rules.get(cat)
            complete, comp_reason = is_rule_complete(cat, rule)
            active, act_reason = is_rule_active(cat, rule, scenario_enabled)
            if not active:
                inactive_categories.append(cat)
                inactive_reasons[cat] = act_reason
            if not complete:
                skipped.append({"path": str((rule or {}).get("directory") if isinstance(rule, dict) else ""), "category": cat, "reason": f"incomplete rule: {comp_reason}"})
                continue
            if not active and not include_inactive:
                skipped.append({"path": str(rule.get("directory") or ""), "category": cat, "reason": act_reason})
                continue

            age_cands, cap_pool, cat_sk = self._scan_category(
                cat, rule, cfg, now=now, pins=pins,
                active_paths=active_paths, active_ids=active_ids, active_rule=active,
            )
            candidates.extend(age_cands)
            skipped.extend(cat_sk)
            if cat == "butler_runs":
                butler_age_freed = sum(int(c["bytes"]) for c in age_cands)
                butler_cap_pool = cap_pool

        butler_projected_bytes = max(0, butler_current_bytes - butler_age_freed)
        cap_missed_reason = None
        if "butler_runs" in selected and butler_complete and (butler_active or include_inactive):
            if butler_projected_bytes > cap_bytes:
                butler_cap_pool.sort(key=lambda item: (item["_timestamp"], item["path"]))
                for item in butler_cap_pool:
                    if butler_projected_bytes <= cap_bytes:
                        break
                    candidates.append(item)
                    butler_projected_bytes = max(0, butler_projected_bytes - int(item["bytes"]))
            if butler_projected_bytes > cap_bytes:
                preserved_pub = sum(
                    1 for c in candidates
                    if c["category"] == "butler_runs" and c["action"] == "prune_intermediates"
                )
                cap_missed_reason = self._explain_cap_miss(
                    butler_projected_bytes, cap_bytes, skipped, [], preserved_published=preserved_pub,
                )
        elif "butler_runs" in selected and butler_current_bytes > cap_bytes:
            cap_missed_reason = self._explain_cap_miss(
                butler_current_bytes, cap_bytes, skipped, [],
                inactive_reason=butler_inactive_reason if not butler_active else None,
            )

        public_candidates = [self._public_candidate(c) for c in candidates]
        result = {
            "dry_run": True,
            "candidates": public_candidates,
            "skipped": skipped,
            "total_candidate_bytes": sum(c["bytes"] for c in public_candidates),
            "butler_runs_current_bytes": butler_current_bytes,
            "butler_runs_projected_bytes": butler_projected_bytes,
            "butler_runs_cap_bytes": cap_bytes,
            "butler_runs_cap_missed_reason": cap_missed_reason,
            "inactive_categories": inactive_categories,
            "inactive_reasons": inactive_reasons,
        }
        result["report"] = format_report(result, diagnostics=self.diagnostics)
        return result

    def run(
        self,
        *,
        trigger: str = "scheduled",
        categories=None,
        force_dry_run: bool = False,
        notify_on_run: bool = False,
    ) -> dict:
        """Execute retention cleanup for explicitly activated rules (or dry run if ``force_dry_run=True``)."""
        with self._lock:
            started_at = float(self.clock())
            scenario_enabled, cfg = self._get_config()

            if force_dry_run:
                dry = self.dry_run(categories=categories, include_inactive=True)
                finished_at = float(self.clock())
                run_id = new_id("ret")
                result = {
                    "id": run_id,
                    "executed": True,
                    "trigger": trigger,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "removed": [],
                    "removed_count": 0,
                    "removed_bytes": 0,
                    "skipped_count": len(dry["skipped"]),
                    "failed": [],
                    "failed_count": 0,
                    "butler_runs_remaining_bytes": dry["butler_runs_projected_bytes"],
                    **dry,
                }
                result["report"] = format_report(result, diagnostics=self.diagnostics)
                self._record_run(result)
                return result

            if trigger == "scheduled" and not scenario_enabled:
                return {
                    "executed": False,
                    "dry_run": False,
                    "trigger": trigger,
                    "reason": "retention scenario not activated",
                    "removed": [],
                    "removed_count": 0,
                    "removed_bytes": 0,
                    "skipped": [],
                    "skipped_count": 0,
                    "failed": [],
                    "failed_count": 0,
                }

            rules = cfg.get("rules") if isinstance(cfg.get("rules"), dict) else {}
            selected = self._select_categories(categories)
            now = started_at
            pins = self._load_pins()
            active_paths, active_ids = self._load_active_operation_refs()
            cap_bytes = self._effective_cap_bytes(cfg)

            removed: list[dict] = []
            skipped: list[dict] = []
            failed: list[dict] = []
            inactive_categories: list[str] = []
            inactive_reasons: dict[str, str] = {}
            butler_cap_pool: list[dict] = []

            for cat in selected:
                rule = rules.get(cat)
                active, reason = is_rule_active(cat, rule, scenario_enabled)
                if not active:
                    inactive_categories.append(cat)
                    inactive_reasons[cat] = reason
                    skipped.append({
                        "path": str(rule.get("directory") or "") if isinstance(rule, dict) else "",
                        "category": cat,
                        "reason": reason,
                    })
                    continue

                age_cands, cap_pool, cat_sk = self._scan_category(
                    cat, rule, cfg, now=now, pins=pins,
                    active_paths=active_paths, active_ids=active_ids, active_rule=True,
                )
                skipped.extend(cat_sk)
                if cat == "butler_runs":
                    butler_cap_pool = cap_pool

                for item in age_cands:
                    ok, freed, fail_reason, err_text = self._execute_candidate(item)
                    if ok:
                        removed.append({
                            "path": item["path"],
                            "category": item["category"],
                            "action": item["action"],
                            "bytes": int(freed),
                            "rule": item["rule"],
                        })
                    else:
                        failed.append({
                            "path": item["path"],
                            "category": item["category"],
                            "reason": fail_reason or "delete_failed",
                            "error": err_text or "",
                        })

            # Enforce 2 GB size cap ONLY on butler_runs, ONLY when butler_runs rule is active (DEC-002).
            butler_rule = rules.get("butler_runs")
            butler_complete, _ = is_rule_complete("butler_runs", butler_rule)
            butler_active, butler_inactive_reason = is_rule_active("butler_runs", butler_rule, scenario_enabled)
            butler_root = _resolve_dir(butler_rule["directory"], self.home) if butler_complete else None
            butler_remaining_bytes = None
            butler_cap_missed_reason = None

            if butler_root is not None and butler_root.is_dir() and not butler_root.is_symlink():
                butler_remaining_bytes = _entry_size(butler_root)
                if "butler_runs" in selected and butler_active:
                    if butler_remaining_bytes > cap_bytes:
                        butler_cap_pool.sort(key=lambda item: (item["_timestamp"], item["path"]))
                        for item in butler_cap_pool:
                            if butler_remaining_bytes <= cap_bytes:
                                break
                            ok, freed, fail_reason, err_text = self._execute_candidate(item)
                            if ok:
                                removed.append({
                                    "path": item["path"],
                                    "category": item["category"],
                                    "action": item["action"],
                                    "bytes": int(freed),
                                    "rule": item["rule"],
                                })
                                butler_remaining_bytes = _entry_size(butler_root)
                            else:
                                failed.append({
                                    "path": item["path"],
                                    "category": item["category"],
                                    "reason": fail_reason or "delete_failed",
                                    "error": err_text or "",
                                })
                    if butler_remaining_bytes > cap_bytes:
                        preserved_pub = sum(
                            1 for r in removed
                            if r["category"] == "butler_runs" and r["action"] == "prune_intermediates"
                        )
                        butler_cap_missed_reason = self._explain_cap_miss(
                            butler_remaining_bytes, cap_bytes, skipped, failed, preserved_published=preserved_pub,
                        )
                elif "butler_runs" in selected and not butler_active and butler_remaining_bytes > cap_bytes:
                    butler_cap_missed_reason = self._explain_cap_miss(
                        butler_remaining_bytes, cap_bytes, skipped, failed,
                        inactive_reason=butler_inactive_reason,
                    )
            elif butler_root is not None:
                butler_remaining_bytes = 0

            finished_at = float(self.clock())
            run_id = new_id("ret")
            result = {
                "id": run_id,
                "executed": True,
                "dry_run": False,
                "trigger": trigger,
                "started_at": started_at,
                "finished_at": finished_at,
                "removed": removed,
                "removed_count": len(removed),
                "removed_bytes": sum(r["bytes"] for r in removed),
                "skipped": skipped,
                "skipped_count": len(skipped),
                "failed": failed,
                "failed_count": len(failed),
                "inactive_categories": inactive_categories,
                "inactive_reasons": inactive_reasons,
                "butler_runs_remaining_bytes": butler_remaining_bytes,
                "butler_runs_cap_bytes": cap_bytes,
                "butler_runs_cap_missed_reason": butler_cap_missed_reason,
            }
            result["report"] = format_report(result, diagnostics=self.diagnostics)
            self._record_run(result)

            if self.notify is not None and (trigger == "scheduled" or notify_on_run):
                try:
                    self.notify(result["report"], f"retention:{run_id}")
                except Exception as exc:
                    self.diagnostics.record("retention.notify_failed", {"run_id": run_id, "error": str(exc)})

            return result

    def _record_run(self, result: dict) -> None:
        summary_payload = {
            "removed_count": result["removed_count"],
            "removed_bytes": result["removed_bytes"],
            "skipped_count": result["skipped_count"],
            "failed_count": result["failed_count"],
            "inactive_categories": result.get("inactive_categories") or [],
            "butler_runs_cap_bytes": result.get("butler_runs_cap_bytes"),
            "report": result.get("report") or "",
        }
        try:
            with self.store.transaction(guard=False) as db:
                db.execute(
                    "INSERT INTO retention_runs("
                    "id, started_at, finished_at, dry_run, trigger, removed_count, removed_bytes, "
                    "skipped_count, failed_count, butler_runs_remaining_bytes, butler_runs_cap_missed_reason, summary"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        result["id"],
                        float(result["started_at"]),
                        float(result["finished_at"]),
                        1 if result.get("dry_run") else 0,
                        str(result.get("trigger") or "scheduled"),
                        int(result["removed_count"]),
                        int(result["removed_bytes"]),
                        int(result["skipped_count"]),
                        int(result["failed_count"]),
                        result.get("butler_runs_remaining_bytes"),
                        result.get("butler_runs_cap_missed_reason"),
                        dumps(summary_payload),
                    ),
                )
        except OSError:
            pass
        self.diagnostics.record(
            "retention.completed",
            {
                "id": result["id"],
                "dry_run": bool(result.get("dry_run")),
                "trigger": result.get("trigger"),
                "removed_count": result["removed_count"],
                "removed_bytes": result["removed_bytes"],
                "skipped_count": result["skipped_count"],
                "failed_count": result["failed_count"],
                "butler_runs_remaining_bytes": result.get("butler_runs_remaining_bytes"),
                "butler_runs_cap_missed_reason": result.get("butler_runs_cap_missed_reason"),
            },
        )

    def maybe_run(self) -> dict | None:
        """Scheduled once-per-local-day entry point; does nothing when scenario is disabled."""
        scenario_enabled, cfg = self._get_config()
        if not scenario_enabled:
            return None
        slot = cfg.get("time") or "03:30"
        zone_name = cfg.get("zone") or "America/Chicago"
        zone = ZoneInfo(zone_name)
        now = float(self.clock())
        local = dt.datetime.fromtimestamp(now, zone)
        hour, minute = (int(part) for part in str(slot).split(":", 1))
        due = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if local < due:
            return None
        today = local.date().isoformat()
        if self.store.meta("retention_last_day") == today:
            return None
        result = self.run(trigger="scheduled")
        if result.get("executed"):
            self.store.set_meta("retention_last_day", today, guard=False)
        return result
