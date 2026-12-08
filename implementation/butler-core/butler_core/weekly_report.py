"""Weekly health and model-cost report (REQ-003, DEC-003, DEC-004, DEC-008, DEC-009).

Collects weekly health metrics and model-family usage/cost summaries across a
rolling 7-day window and delivers the identical reporting period to both the
Butler display and owner Telegram.

Module boundary (``test_boundaries.py``): imports only stdlib plus
``butler_core.diagnostics`` and ``butler_core.store``. External I/O side effects
(display presentation, Telegram delivery, process/disk sampling) arrive as
injectable callables.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from zoneinfo import ZoneInfo

from .diagnostics import SECRET_VALUE, mask_text
from .store import dumps, loads

# ── Constants & Patterns ──────────────────────────────────────────────────────

DISPLAY_TITLE_LIMIT = 120
DISPLAY_MARKDOWN_LIMIT = 8000
TELEGRAM_TEXT_LIMIT = 4000
CAUSE_LIMIT = 80
RESTART_CORRELATION_WINDOW_S = 15.0
CODEX_THREAD_OVERLAP_GRACE_S = 15.0
COST_DEDUP_WINDOW_S = 90.0
DIR_SIZE_MAX_ENTRIES = 20_000

_CODEX_TOKENS_RE = re.compile(r"tokens\s+used\s*(?::|\r?\n)\s*([0-9][0-9,]*)", re.IGNORECASE)
_ISO_PREFIX_RE = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s*"
)
_RESTART_REASON_RE = re.compile(r"restarting\s*\(\s*reason\s*:\s*([^)\r\n]+)\)", re.IGNORECASE)
_SHUTDOWN_SIGNAL_RE = re.compile(r"received\s+(SIG[A-Z0-9]+)\s*;\s*shutting\s+down", re.IGNORECASE)
_GENERIC_SHUTDOWN_RE = re.compile(r"\bshutting\s+down(?:\s+gateway)?\b", re.IGNORECASE)
_GENERIC_RESTART_RE = re.compile(r"(?:health-monitor|gateway)[^\r\n]{0,60}\brestarting\b", re.IGNORECASE)

# Additional secret redaction patterns on top of diagnostics.SECRET_VALUE
_EXTRA_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(
        r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|bot[_-]?token|client[_-]?secret|"
        r"password|passwd|secret|token|authorization)\s*[:=]\s*['\"]?([^\s'\",;]{6,})['\"]?"
    ),
)

# Known long-running Butler / OpenClaw processes; order matters (most specific first).
_PROCESS_MATCHERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("butler-core", re.compile(r"(?:butler_core|butler-core|ButlerCore\.app)", re.IGNORECASE)),
    ("Butler.app", re.compile(r"Butler\.app", re.IGNORECASE)),
    ("butler-ambient", re.compile(r"(?:butler_ambient|butler-ambient|ButlerAwareness\.app)", re.IGNORECASE)),
    ("openclaw-gateway", re.compile(r"openclaw.*gateway", re.IGNORECASE)),
    ("openclaw", re.compile(r"(?:/|node_modules/)openclaw(?:\b|/|\.)", re.IGNORECASE)),
    ("tg-userbot", re.compile(r"tg-userbot", re.IGNORECASE)),
    ("llama-server", re.compile(r"llama-server", re.IGNORECASE)),
    ("ollama", re.compile(r"(?:\bollama\s+serve\b|Ollama\.app)", re.IGNORECASE)),
    ("whisper-server", re.compile(r"whisper[-_]server", re.IGNORECASE)),
    ("ngrok", re.compile(r"\bngrok\b", re.IGNORECASE)),
)

_RUN_CONTAINER_DIRS = frozenset({"drafts", "recovery"})
_USAGE_LABELS = {
    "observed": "observed",
    "observed_zero": "observed zero",
    "incomplete": "incomplete",
    "missing": "missing data",
}


# ── Configuration ─────────────────────────────────────────────────────────────

def default_config(home: str | Path | None = None) -> dict[str, Any]:
    """Return default weekly report configuration anchored at ``home`` (or ``Path.home()``)."""
    root = Path(home) if home is not None else Path.home()
    data_volume = "/System/Volumes/Data"
    if not Path(data_volume).exists():
        data_volume = str(root)
    return {
        "enabled": True,
        "weekday": 6,  # Sunday (0=Mon .. 6=Sun, DEC-008)
        "time": "10:00",
        "zone": "America/Chicago",
        "window_days": 7,
        "data_volume": data_volume,
        "display_socket": str(root / ".local/share/butler-ambient/ambient.sock"),
        "cost_log": str(root / ".openclaw/workspace-butler/logs/cost.jsonl"),
        "codex_db": str(root / ".codex/state_5.sqlite"),
        "openclaw_db": str(root / ".openclaw/state/openclaw.sqlite"),
        "butler_agent_db": str(root / ".openclaw/agents/butler/agent/openclaw-agent.sqlite"),
        "cron_runs_dir": str(root / ".openclaw/cron/runs"),
        "gateway_log": str(root / "Library/Logs/openclaw/gateway.log"),
        "gateway_archive_dir": str(root / ".local/share/butler-core/gateway-logs"),
        "dispatches_dir": str(root / ".openclaw/workspace-butler/state/dispatches"),
        "butler_runs_dir": str(root / ".openclaw/workspace-butler/runs"),
        "bamberg_runs_dir": str(root / ".openclaw/workspace-bamberg-news/runs/news-video"),
        "butler_workspaces": [
            str(root / ".openclaw/workspace-butler"),
            str(root / ".openclaw/workspace-bamberg-news"),
            str(root / ".openclaw/workspace-tetyana-dyck"),
        ],
    }


def _resolve_config(config_provider: Any) -> dict[str, Any]:
    raw = config_provider() if callable(config_provider) else config_provider
    cfg = default_config()
    if isinstance(raw, dict):
        if isinstance(raw.get("weekly_report"), dict):
            sub = dict(raw["weekly_report"])
            if "enabled" not in sub:
                scenarios = raw.get("scenarios")
                if isinstance(scenarios, dict) and isinstance(scenarios.get("weekly_report"), dict):
                    if "enabled" in scenarios["weekly_report"]:
                        sub["enabled"] = bool(scenarios["weekly_report"]["enabled"])
            cfg.update(sub)
        else:
            cfg.update(raw)
    return cfg


# ── Parsing, Sanitization & Utility Helpers ───────────────────────────────────

def sanitize_report_text(text: str) -> str:
    """Strip secrets, bearer tokens, API keys, and private keys from report output."""
    if not text:
        return ""
    cleaned = SECRET_VALUE.sub("[secret]", str(text))
    cleaned = _EXTRA_SECRET_PATTERNS[0].sub("[secret]", cleaned)
    cleaned = _EXTRA_SECRET_PATTERNS[1].sub("Bearer [secret]", cleaned)
    cleaned = _EXTRA_SECRET_PATTERNS[2].sub("[secret]", cleaned)
    cleaned = _EXTRA_SECRET_PATTERNS[3].sub("[secret]", cleaned)
    cleaned = _EXTRA_SECRET_PATTERNS[4].sub(r"\1=[secret]", cleaned)
    return cleaned


def _safe_error(error: BaseException | str) -> str:
    text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
    text = sanitize_report_text(mask_text(" ".join(text.split())))
    return text[:160]


def _sanitize_cause(text: str | None) -> str:
    if not text:
        return "unknown"
    cleaned = _ISO_PREFIX_RE.sub("", str(text).strip())
    cleaned = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", cleaned)
    cleaned = sanitize_report_text(mask_text(" ".join(cleaned.split())))
    cleaned = cleaned.strip(" -:;.,")
    if not cleaned or cleaned.lower() in ("none", "null", "n/a", "unknown"):
        return "unknown"
    return cleaned[:CAUSE_LIMIT]


def _parse_timestamp(value: Any, default_tz: dt.tzinfo | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        if v <= 0:
            return None
        return v / 1000.0 if abs(v) > 1e11 else v
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            num = float(raw)
            return num / 1000.0 if abs(num) > 1e11 else num
        except ValueError:
            pass
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            parsed = dt.datetime.fromisoformat(iso)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=default_tz) if default_tz is not None else parsed.astimezone()
        return parsed.timestamp()
    return None


def _parse_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_codex_tokens_from_text(text: str) -> int | None:
    """Extract Codex ``tokens used\\n<N>`` total token count from stderr/log text."""
    if not text:
        return None
    matches = _CODEX_TOKENS_RE.findall(text)
    if not matches:
        return None
    return _parse_int(matches[-1])


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _open_sqlite_ro(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(f"database not found: {path.name}")
    uri = f"file:{quote(str(path.resolve()), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(r[1]) for r in rows}


def _model_family(provider_or_backend: Any, model: Any = None) -> str:
    provider = str(provider_or_backend or "").strip().lower()
    model_str = str(model or "").strip().lower()
    combined = f"{provider} {model_str}"
    if "codex" in combined:
        return "codex"
    if "claude" in combined or "anthropic" in combined:
        return "claude"
    if "gemini" in combined or "google" in combined:
        return "gemini"
    if "ollama" in combined or "llama" in model_str:
        return "ollama"
    if "openai" in provider or model_str.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    if provider:
        if ":" in provider:
            provider = provider.split(":")[-1]
        return provider
    return "other"


def _normalize_outcome(raw: Any) -> str:
    if raw is None:
        return "unknown"
    text = str(raw).strip().lower()
    if text in ("succeeded", "success", "ok", "done", "rendered", "completed", "published"):
        return "succeeded"
    if text in ("failed", "fail", "error", "errored", "timeout", "timed_out", "denied"):
        return "failed"
    if text in ("cancelled", "canceled", "aborted", "stopped"):
        return "cancelled"
    if text in ("interrupted", "lost", "killed"):
        return "interrupted"
    if text in ("running", "in_progress", "started", "queued", "pending", "dispatching"):
        return "running"
    return text or "unknown"


def _normalize_kind(kind: str, stable_id: str) -> str:
    low = (kind or "").strip().lower()
    if low in ("dispatch", "dispatches") or stable_id.startswith("dispatch:"):
        return "dispatch"
    if low in ("butler_run", "butler_runs") or stable_id.startswith("butler_run:"):
        return "butler_run"
    if low in ("bamberg_run", "bamberg_runs") or stable_id.startswith("bamberg_run:"):
        return "bamberg_run"
    return low or "other"


def _is_under_workspace(cwd: str | None, workspaces: list[str]) -> bool:
    if not cwd or not isinstance(cwd, str):
        return False
    cwd_candidates = {os.path.normpath(cwd)}
    try:
        if os.path.exists(cwd):
            cwd_candidates.add(os.path.realpath(cwd))
    except OSError:
        pass
    for ws in workspaces:
        if not ws:
            continue
        ws_candidates = {os.path.normpath(ws)}
        try:
            if os.path.exists(ws):
                ws_candidates.add(os.path.realpath(ws))
        except OSError:
            pass
        for c in cwd_candidates:
            for w in ws_candidates:
                if c == w or c.startswith(w + os.sep):
                    return True
    return False


def _week_key(local_dt: dt.datetime) -> str:
    iso = local_dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _format_period_label(start_ts: float, end_ts: float, zone_name: str) -> str:
    zone = ZoneInfo(zone_name)
    start_dt = dt.datetime.fromtimestamp(start_ts, zone)
    end_dt = dt.datetime.fromtimestamp(end_ts, zone)
    tz_abbr = end_dt.tzname() or zone_name
    return f"{start_dt.strftime('%Y-%m-%d %H:%M')} – {end_dt.strftime('%Y-%m-%d %H:%M')} {tz_abbr}"


def _format_bytes(num_bytes: int | float | None) -> str:
    if num_bytes is None:
        return "unavailable"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def _format_tokens(count: int | None) -> str:
    if count is None:
        return "n/a"
    return f"{int(count):,}"


def _dir_size(path: Path, max_entries: int = DIR_SIZE_MAX_ENTRIES) -> tuple[int | None, bool]:
    """Compute approximate directory byte size with a hard entry cap."""
    if not path.is_dir():
        return None, False
    total = 0
    seen = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    seen += 1
                    if seen > max_entries:
                        return total, True
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, False


# ── Deduplicated Outcome Collection (I-2, DEC-003) ────────────────────────────

def _read_dispatch_folder(folder: Path, default_tz: dt.tzinfo) -> dict[str, Any] | None:
    meta = _read_json_file(folder / "meta.json") or {}
    result = _read_json_file(folder / "result.json") or {}

    started_at = _parse_timestamp(meta.get("started_at_ts") or meta.get("started_at"), default_tz)
    finished_at = _parse_timestamp(
        result.get("finished_at_ts") or result.get("finished_at") or meta.get("finished_at"),
        default_tz,
    )
    try:
        mtime = folder.stat().st_mtime
    except OSError:
        mtime = None
    occurred_at = finished_at or started_at or mtime
    if occurred_at is None:
        return None

    exit_code = result.get("exit_code")
    if result:
        if result.get("outcome"):
            outcome = _normalize_outcome(result["outcome"])
        elif exit_code == 0:
            outcome = "succeeded"
        elif exit_code == -15 or result.get("cancelled_by"):
            outcome = "cancelled"
        elif result.get("interrupted"):
            outcome = "interrupted"
        elif exit_code is not None:
            outcome = "failed"
        else:
            outcome = _normalize_outcome(meta.get("status"))
    else:
        outcome = _normalize_outcome(meta.get("status"))

    backend = str(meta.get("backend") or result.get("backend") or "").strip().lower() or None
    model = str(meta.get("model") or result.get("model") or "").strip() or None
    task_kind = str(meta.get("task_kind") or result.get("task_kind") or "").strip() or None
    project_path = str(meta.get("project_path") or "").strip() or None

    input_tokens = _parse_int(result.get("input_tokens"))
    output_tokens = _parse_int(result.get("output_tokens"))
    total_tokens = _parse_int(result.get("total_tokens"))
    estimated_cost_usd = _parse_float(result.get("estimated_cost_usd"))

    # Codex dispatches historically wrote input_tokens=0/output_tokens=0 placeholders
    # while printing `tokens used\n<N>` to stderr.log.
    if backend == "codex":
        if not total_tokens or total_tokens <= 0:
            if (input_tokens or 0) + (output_tokens or 0) > 0:
                total_tokens = (input_tokens or 0) + (output_tokens or 0)
            else:
                total_tokens = _extract_codex_tokens_from_folder(folder)
        if input_tokens == 0 and output_tokens == 0:
            input_tokens = None
            output_tokens = None
    else:
        if (total_tokens is None or total_tokens <= 0) and ((input_tokens or 0) + (output_tokens or 0) > 0):
            total_tokens = (input_tokens or 0) + (output_tokens or 0)

    record_meta: dict[str, Any] = {
        "dispatch_id": folder.name,
        "backend": backend,
        "model": model,
        "task_kind": task_kind,
        "project_path": project_path,
        "started_at": started_at,
        "finished_at": finished_at,
        "exit_code": exit_code,
        "duration_sec": _parse_float(result.get("duration_sec")),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": estimated_cost_usd,
    }
    return {
        "stable_id": f"dispatch:{folder.name}",
        "kind": "dispatch",
        "outcome": outcome,
        "occurred_at": occurred_at,
        "meta": {k: v for k, v in record_meta.items() if v is not None},
        "sources": ["folder"],
    }


def _extract_codex_tokens_from_folder(folder: Path) -> int | None:
    for filename in ("stderr.log", "output.log"):
        path = folder / filename
        if not path.is_file() or path.is_symlink():
            continue
        try:
            size = path.stat().st_size
            with open(path, "rb") as stream:
                if size > 512 * 1024:
                    stream.seek(size - 512 * 1024)
                text = stream.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        tokens = parse_codex_tokens_from_text(text)
        if tokens is not None and tokens > 0:
            return tokens
    return None


def _read_run_folder(folder: Path, kind: str, default_tz: dt.tzinfo) -> dict[str, Any] | None:
    docs: list[dict[str, Any]] = []
    for fname in ("result.json", "run.json", "status.json", "meta.json", ".butler-news-video-run.json"):
        parsed = _read_json_file(folder / fname)
        if parsed is not None:
            docs.append(parsed)

    occurred_at = None
    for doc in docs:
        for field in (
            "finished_at_ts",
            "finished_at",
            "completed_at",
            "rendered_at",
            "occurred_at",
            "updated_at",
            "started_at_ts",
            "started_at",
            "created_at",
        ):
            ts = _parse_timestamp(doc.get(field), default_tz)
            if ts is not None:
                occurred_at = ts
                break
        if occurred_at is not None:
            break
    if occurred_at is None:
        marker = folder / "SUCCESS"
        try:
            occurred_at = marker.stat().st_mtime if marker.exists() else folder.stat().st_mtime
        except OSError:
            return None

    outcome = "unknown"
    for doc in docs:
        if doc.get("outcome") is not None:
            outcome = _normalize_outcome(doc["outcome"])
            break
        if doc.get("exit_code") is not None:
            code = doc["exit_code"]
            outcome = "succeeded" if code == 0 else ("cancelled" if code == -15 else "failed")
            break
        if doc.get("status") is not None:
            outcome = _normalize_outcome(doc["status"])
            break
        if doc.get("state") is not None:
            outcome = _normalize_outcome(doc["state"])
            break
        if doc.get("ok") is True or doc.get("success") is True:
            outcome = "succeeded"
            break
        if doc.get("ok") is False or doc.get("success") is False:
            outcome = "failed"
            break
    if outcome == "unknown":
        if (folder / "SUCCESS").exists():
            outcome = "succeeded"
        elif (folder / "FAILED").exists() or (folder / "ERROR").exists():
            outcome = "failed"

    meta: dict[str, Any] = {"run_name": folder.name}
    for doc in docs:
        for key in ("episode_id", "profile", "status", "duration_seconds", "estimated_tts_cost_usd"):
            if key in doc and doc[key] is not None and key not in meta:
                meta[key] = doc[key]

    return {
        "stable_id": f"{kind}:{folder.name}",
        "kind": kind,
        "outcome": outcome,
        "occurred_at": occurred_at,
        "meta": meta,
        "sources": ["folder"],
    }


def _merge_outcome(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge a retained folder and a durable reporting_record for the same stable_id (count ONCE)."""
    merged = dict(existing)
    if merged.get("outcome") in (None, "", "unknown") and incoming.get("outcome") not in (None, "", "unknown"):
        merged["outcome"] = incoming["outcome"]
    if merged.get("occurred_at") is None and incoming.get("occurred_at") is not None:
        merged["occurred_at"] = incoming["occurred_at"]

    meta = dict(existing.get("meta") or {})
    for key, val in (incoming.get("meta") or {}).items():
        if val is None:
            continue
        cur = meta.get(key)
        if cur is None or cur == "":
            meta[key] = val
        elif key in ("total_tokens", "input_tokens", "output_tokens", "estimated_cost_usd") and cur == 0 and val:
            meta[key] = val
    merged["meta"] = meta

    sources = list(existing.get("sources") or [])
    for src in incoming.get("sources") or []:
        if src not in sources:
            sources.append(src)
    merged["sources"] = sources
    return merged


def _collect_outcomes(
    store: Any,
    cfg: dict[str, Any],
    period_start: float,
    period_end: float,
    default_tz: dt.tzinfo,
) -> tuple[dict[str, dict[str, Any]], dict[str, bool], list[dict[str, str]]]:
    """Combine durable ``reporting_records`` and retained folders, deduplicated by ``stable_id``."""
    records: dict[str, dict[str, Any]] = {}
    availability = {
        "reporting_records": True,
        "dispatches_dir": False,
        "butler_runs_dir": False,
        "bamberg_runs_dir": False,
    }
    unavailable: list[dict[str, str]] = []

    # 1. Durable reporting_records from core.sqlite3
    try:
        rows = store.query(
            "SELECT stable_id, kind, outcome, occurred_at, meta FROM reporting_records "
            "WHERE occurred_at >= ? AND occurred_at <= ?",
            (period_start, period_end),
        )
        for row in rows:
            sid = str(row["stable_id"])
            kind = _normalize_kind(str(row["kind"]), sid)
            meta = loads(row["meta"], {})
            if not isinstance(meta, dict):
                meta = {}
            rec = {
                "stable_id": sid,
                "kind": kind,
                "outcome": _normalize_outcome(row["outcome"]),
                "occurred_at": float(row["occurred_at"]),
                "meta": meta,
                "sources": ["reporting_record"],
            }
            records[sid] = _merge_outcome(records[sid], rec) if sid in records else rec
    except Exception as error:
        availability["reporting_records"] = False
        unavailable.append({"source": "reporting_records", "reason": _safe_error(error)})

    # 2. Retained dispatch folders
    dispatches_path = Path(cfg["dispatches_dir"])
    try:
        if not dispatches_path.is_dir():
            raise FileNotFoundError(f"directory not found: {dispatches_path.name}")
        entries = list(dispatches_path.iterdir())
        availability["dispatches_dir"] = True
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            parsed = _read_dispatch_folder(entry, default_tz)
            if parsed is None:
                continue
            if not (period_start <= parsed["occurred_at"] <= period_end):
                continue
            sid = parsed["stable_id"]
            records[sid] = _merge_outcome(records[sid], parsed) if sid in records else parsed
    except Exception as error:
        unavailable.append({"source": "dispatches_dir", "reason": _safe_error(error)})

    # 3. Retained Butler runs folders (direct run dirs AND news-video/*)
    butler_runs_path = Path(cfg["butler_runs_dir"])
    try:
        if not butler_runs_path.is_dir():
            raise FileNotFoundError(f"directory not found: {butler_runs_path.name}")
        candidates: list[Path] = []
        for entry in butler_runs_path.iterdir():
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            if entry.name in _RUN_CONTAINER_DIRS:
                continue
            if entry.name == "news-video":
                try:
                    for child in entry.iterdir():
                        if (
                            child.name.startswith(".")
                            or child.is_symlink()
                            or not child.is_dir()
                            or child.name in _RUN_CONTAINER_DIRS
                        ):
                            continue
                        candidates.append(child)
                except OSError:
                    pass
            else:
                candidates.append(entry)
        availability["butler_runs_dir"] = True
        for folder in candidates:
            parsed = _read_run_folder(folder, "butler_run", default_tz)
            if parsed is None:
                continue
            if not (period_start <= parsed["occurred_at"] <= period_end):
                continue
            sid = parsed["stable_id"]
            records[sid] = _merge_outcome(records[sid], parsed) if sid in records else parsed
    except Exception as error:
        unavailable.append({"source": "butler_runs_dir", "reason": _safe_error(error)})

    # 4. Retained Bamberg runs folders
    bamberg_runs_path = Path(cfg["bamberg_runs_dir"])
    try:
        if not bamberg_runs_path.is_dir():
            raise FileNotFoundError(f"directory not found: {bamberg_runs_path.name}")
        entries = list(bamberg_runs_path.iterdir())
        availability["bamberg_runs_dir"] = True
        for entry in entries:
            if (
                entry.name.startswith(".")
                or entry.is_symlink()
                or not entry.is_dir()
                or entry.name in _RUN_CONTAINER_DIRS
            ):
                continue
            parsed = _read_run_folder(entry, "bamberg_run", default_tz)
            if parsed is None:
                continue
            if not (period_start <= parsed["occurred_at"] <= period_end):
                continue
            sid = parsed["stable_id"]
            records[sid] = _merge_outcome(records[sid], parsed) if sid in records else parsed
    except Exception as error:
        unavailable.append({"source": "bamberg_runs_dir", "reason": _safe_error(error)})

    return records, availability, unavailable


# ── Health Metric Collectors (I-5) ────────────────────────────────────────────

def _collect_disk(cfg: dict[str, Any], disk_sampler: Callable[[str], Any]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    volume = str(cfg.get("data_volume") or "")
    try:
        usage = disk_sampler(volume)
        if isinstance(usage, dict):
            total = int(usage["total"])
            used = int(usage["used"])
            free = int(usage["free"])
        else:
            total = int(usage.total)
            used = int(usage.used)
            free = int(usage.free)
        used_pct = round((used / total) * 100.0, 1) if total > 0 else 0.0
    except Exception as error:
        reason = _safe_error(error)
        return (
            {"status": "unavailable", "reason": reason, "path": volume},
            [{"source": "disk", "reason": reason}],
        )

    butler_dirs: dict[str, dict[str, Any]] = {}
    for label, key in (
        ("butler_runs", "butler_runs_dir"),
        ("bamberg_runs", "bamberg_runs_dir"),
        ("dispatches", "dispatches_dir"),
    ):
        raw_path = cfg.get(key)
        if not raw_path:
            continue
        try:
            size_bytes, truncated = _dir_size(Path(raw_path))
            if size_bytes is not None:
                butler_dirs[label] = {"bytes": size_bytes, "truncated": truncated}
        except Exception:
            continue

    return (
        {
            "status": "ok",
            "path": volume,
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "used_pct": used_pct,
            "butler_dirs": butler_dirs,
        },
        [],
    )


def _iter_log_lines(path: Path):
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                yield line
    else:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                yield line


def _extract_log_restart_event(line: str, default_tz: dt.tzinfo) -> dict[str, Any] | None:
    """Inspect one gateway log line (plain text or tslog JSON) and return a sanitized restart event or None.

    Never stores or returns the raw log line.
    """
    stripped = line.strip()
    if not stripped:
        return None
    ts: float | None = None
    text = stripped

    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            meta = obj.get("_meta") if isinstance(obj.get("_meta"), dict) else {}
            ts = _parse_timestamp(obj.get("time") or obj.get("timestamp") or meta.get("date"), default_tz)
            parts = []
            for key in ("0", "1", "2", "msg", "message", "event"):
                val = obj.get(key)
                if isinstance(val, str):
                    parts.append(val)
                elif isinstance(val, dict):
                    for subkey in ("reason", "event", "message", "msg", "error"):
                        subval = val.get(subkey)
                        if isinstance(subval, str):
                            parts.append(subval)
            text = " ".join(parts)
    else:
        match_ts = _ISO_PREFIX_RE.match(stripped)
        if match_ts:
            ts = _parse_timestamp(match_ts.group(1), default_tz)
            text = stripped[match_ts.end():]

    if ts is None:
        return None

    m_reason = _RESTART_REASON_RE.search(text)
    if m_reason:
        cause = _sanitize_cause(m_reason.group(1))
        return {
            "at": ts,
            "source": "logs",
            "cause": f"reason: {cause}" if cause != "unknown" else "unknown",
            "priority": 2,
        }

    m_sig = _SHUTDOWN_SIGNAL_RE.search(text)
    if m_sig:
        return {
            "at": ts,
            "source": "logs",
            "cause": m_sig.group(1).upper(),
            "priority": 1,
        }

    if _GENERIC_SHUTDOWN_RE.search(text) or _GENERIC_RESTART_RE.search(text):
        return {"at": ts, "source": "logs", "cause": "unknown", "priority": 0}

    return None


def _collect_gateway_restarts(
    store: Any,
    cfg: dict[str, Any],
    period_start: float,
    period_end: float,
    default_tz: dt.tzinfo,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    events: list[dict[str, Any]] = []
    unavailable: list[dict[str, str]] = []
    sources_ok = 0

    # 1. core.sqlite3 diagnostics: watchdog.channel.restart & watchdog.channel.reason/stuck
    try:
        reason_rows = store.query(
            "SELECT at, kind, detail FROM diagnostics "
            "WHERE kind IN ('watchdog.channel.reason', 'watchdog.channel.stuck') "
            "AND at >= ? AND at <= ? ORDER BY at",
            (period_start - 3600.0, period_end + 60.0),
        )
        reasons_timeline: list[tuple[float, str, dict[str, Any]]] = []
        for r in reason_rows:
            d = loads(r["detail"], {})
            if isinstance(d, dict):
                reasons_timeline.append((float(r["at"]), str(r["kind"]), d))

        restart_rows = store.query(
            "SELECT at, detail FROM diagnostics "
            "WHERE kind = 'watchdog.channel.restart' AND at >= ? AND at <= ? ORDER BY at",
            (period_start, period_end),
        )
        sources_ok += 1
        for r in restart_rows:
            at = float(r["at"])
            detail = loads(r["detail"], {})
            if not isinstance(detail, dict):
                detail = {}
            if detail.get("ok") is False:
                continue

            cause = "unknown"
            if detail.get("reason") or detail.get("cause"):
                cause = _sanitize_cause(str(detail.get("reason") or detail.get("cause")))
            else:
                # Look for closest preceding watchdog.channel.stuck within 60s
                for r_at, r_kind, r_detail in reversed(reasons_timeline):
                    if r_at > at + 5.0:
                        continue
                    if r_kind == "watchdog.channel.stuck" and at - r_at <= 60.0:
                        rmap = r_detail.get("reasons")
                        if isinstance(rmap, dict):
                            non_empty = [
                                f"{ch}: {_sanitize_cause(val)}"
                                for ch, val in rmap.items()
                                if val and _sanitize_cause(val) != "unknown"
                            ]
                            if non_empty:
                                cause = _sanitize_cause("watchdog: " + "; ".join(non_empty))
                                break
                        if r_detail.get("reason"):
                            cause = _sanitize_cause("watchdog: " + str(r_detail["reason"]))
                            break
                if cause == "unknown":
                    # Look for closest preceding watchdog.channel.reason within 1h
                    for r_at, r_kind, r_detail in reversed(reasons_timeline):
                        if r_at > at + 5.0:
                            continue
                        if r_kind == "watchdog.channel.reason" and at - r_at <= 3600.0:
                            raw_r = r_detail.get("reason")
                            if raw_r and _sanitize_cause(raw_r) != "unknown":
                                key = str(r_detail.get("key") or "channel")
                                cause = _sanitize_cause(f"watchdog {key}: {raw_r}")
                                break

            events.append({
                "at": at,
                "source": "watchdog",
                "cause": cause,
                "priority": 4 if cause != "unknown" else 0,
            })
    except Exception as error:
        unavailable.append({"source": "diagnostics.gateway_restarts", "reason": _safe_error(error)})

    # 2. openclaw.sqlite gateway_boot_lifecycle (read-only)
    openclaw_path = Path(cfg["openclaw_db"])
    try:
        conn = _open_sqlite_ro(openclaw_path)
        try:
            cols = _table_columns(conn, "gateway_boot_lifecycle")
            if not cols:
                raise sqlite3.OperationalError("table gateway_boot_lifecycle not found")
            ts_col = "started_at_ms" if "started_at_ms" in cols else ("started_at" if "started_at" in cols else None)
            if ts_col is None:
                raise sqlite3.OperationalError("gateway_boot_lifecycle missing timestamp column")
            select_cols = [c for c in (ts_col, "startup_reason", "reason", "outcome") if c in cols]
            rows = conn.execute(f"SELECT {', '.join(select_cols)} FROM gateway_boot_lifecycle").fetchall()
            sources_ok += 1
            for row in rows:
                at = _parse_timestamp(row[ts_col], default_tz)
                if at is None or not (period_start <= at <= period_end):
                    continue
                raw_reason = None
                for field in ("startup_reason", "reason"):
                    if field in cols and row[field]:
                        raw_reason = str(row[field])
                        break
                cause = _sanitize_cause(raw_reason) if raw_reason else "unknown"
                events.append({
                    "at": at,
                    "source": "lifecycle",
                    "cause": cause,
                    "priority": 3 if cause != "unknown" else 0,
                })
        finally:
            conn.close()
    except Exception as error:
        unavailable.append({"source": "openclaw_db.gateway_boot_lifecycle", "reason": _safe_error(error)})

    # 3. gateway.log + rotated gateway.log.1..N + archived gateway_archive_dir/openclaw-*.log
    log_files: list[Path] = []
    gw_log = Path(cfg["gateway_log"])
    gw_archive = Path(cfg["gateway_archive_dir"])
    log_readable = False
    log_errors: list[str] = []

    if gw_log.is_file():
        log_files.append(gw_log)
    try:
        if gw_log.parent.is_dir():
            prefix = gw_log.name + "."
            for sibling in sorted(gw_log.parent.iterdir()):
                if sibling.is_file() and sibling.name.startswith(prefix):
                    log_files.append(sibling)
    except OSError as error:
        log_errors.append(_safe_error(error))

    if gw_archive.is_dir():
        try:
            for item in sorted(gw_archive.iterdir()):
                if item.is_file() and (
                    item.name.startswith("openclaw-") or item.name.startswith("gateway")
                ) and (item.name.endswith(".log") or item.name.endswith(".log.gz") or ".log." in item.name):
                    log_files.append(item)
        except OSError as error:
            log_errors.append(_safe_error(error))

    seen_log_events: set[tuple[int, str]] = set()
    for log_path in log_files:
        try:
            for line in _iter_log_lines(log_path):
                evt = _extract_log_restart_event(line, default_tz)
                if evt is None:
                    continue
                if not (period_start <= evt["at"] <= period_end):
                    continue
                dedup = (int(evt["at"]), evt["cause"])
                if dedup in seen_log_events:
                    continue
                seen_log_events.add(dedup)
                events.append(evt)
            log_readable = True
        except OSError as error:
            log_errors.append(_safe_error(error))

    if log_readable:
        sources_ok += 1
    else:
        reason = log_errors[0] if log_errors else "gateway logs not found"
        unavailable.append({"source": "gateway_logs", "reason": reason})

    if sources_ok == 0:
        return (
            {
                "status": "unavailable",
                "reason": unavailable[0]["reason"] if unavailable else "no gateway restart sources available",
                "total": None,
                "causes": {},
                "unknown_causes": None,
            },
            unavailable,
        )

    # Correlate events across DIFFERENT sources within RESTART_CORRELATION_WINDOW_S
    events.sort(key=lambda e: e["at"])
    clusters: list[dict[str, Any]] = []
    for evt in events:
        matched = None
        for cluster in reversed(clusters):
            if evt["at"] - cluster["at"] > RESTART_CORRELATION_WINDOW_S:
                break
            if evt["source"] not in cluster["sources"]:
                matched = cluster
                break
        if matched is None:
            clusters.append({
                "at": evt["at"],
                "sources": {evt["source"]},
                "cause": evt["cause"],
                "priority": evt["priority"],
            })
        else:
            matched["sources"].add(evt["source"])
            if evt["priority"] > matched["priority"] or (
                matched["cause"] == "unknown" and evt["cause"] != "unknown"
            ):
                matched["cause"] = evt["cause"]
                matched["priority"] = evt["priority"]

    causes: dict[str, int] = {}
    by_source: dict[str, int] = {"watchdog": 0, "lifecycle": 0, "logs": 0}
    unknown_count = 0
    for cluster in clusters:
        cause = cluster["cause"] or "unknown"
        causes[cause] = causes.get(cause, 0) + 1
        if cause == "unknown":
            unknown_count += 1
        for src in cluster["sources"]:
            by_source[src] = by_source.get(src, 0) + 1

    sorted_causes = dict(sorted(causes.items(), key=lambda kv: (-kv[1], kv[0])))
    status = "partial" if unavailable else "ok"
    return (
        {
            "status": status,
            "total": len(clusters),
            "causes": sorted_causes,
            "unknown_causes": unknown_count,
            "by_source": by_source,
        },
        unavailable,
    )


def _classify_cron_run(status: str, error: str | None, summary: str | None, empty_flag: bool) -> str:
    st = (status or "").strip().lower()
    err_low = (error or "").strip().lower()
    sum_low = (summary or "").strip().lower()
    empty_phrase = "agent couldn't generate a response"

    is_empty = (
        st == "empty"
        or empty_flag
        or empty_phrase in sum_low
        or empty_phrase in err_low
        or (st not in ("ok", "succeeded", "running", "error", "failed", "timeout", "timed_out")
            and summary is not None
            and summary.strip() == ""
            and not err_low)
    )
    if is_empty:
        return "empty"
    if st in ("error", "failed", "timeout", "timed_out", "crashed") or bool(err_low):
        return "failed"
    return "ok"


def _collect_cron_runs(
    store: Any,
    cfg: dict[str, Any],
    period_start: float,
    period_end: float,
    default_tz: dt.tzinfo,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    runs: dict[tuple[str, int], dict[str, Any]] = {}
    unavailable: list[dict[str, str]] = []
    sources_ok = 0

    def upsert(job: str, run_at: float, status: str, error: str | None = None,
               summary: str | None = None, empty_flag: bool = False, source: str = "") -> None:
        key = (str(job), int(run_at))
        cls = _classify_cron_run(status, error, summary, empty_flag)
        existing = runs.get(key)
        if existing is None:
            runs[key] = {"job": str(job), "run_at": run_at, "class": cls, "sources": [source]}
            return
        if source and source not in existing["sources"]:
            existing["sources"].append(source)
        # Priority: empty > failed > ok so richer error/empty evidence from any source wins
        rank = {"ok": 0, "failed": 1, "empty": 2}
        if rank[cls] > rank[existing["class"]]:
            existing["class"] = cls

    # 1. core.sqlite3 cron_runs
    try:
        rows = store.query(
            "SELECT job, run_at, status FROM cron_runs WHERE run_at >= ? AND run_at <= ?",
            (period_start, period_end),
        )
        sources_ok += 1
        for row in rows:
            upsert(str(row["job"]), float(row["run_at"]), str(row["status"]), source="core_db")
    except Exception as error:
        unavailable.append({"source": "core_db.cron_runs", "reason": _safe_error(error)})

    # 2. openclaw.sqlite cron_run_receipts (read-only)
    openclaw_path = Path(cfg["openclaw_db"])
    try:
        conn = _open_sqlite_ro(openclaw_path)
        try:
            cols = _table_columns(conn, "cron_run_receipts")
            if not cols:
                raise sqlite3.OperationalError("table cron_run_receipts not found")
            ts_col = next((c for c in ("started_at_ms", "run_at_ms", "finished_at_ms", "run_at") if c in cols), None)
            job_col = "job_id" if "job_id" in cols else ("job" if "job" in cols else None)
            if ts_col is None or job_col is None:
                raise sqlite3.OperationalError("cron_run_receipts missing required columns")
            wanted = [c for c in (job_col, ts_col, "status", "error_text", "error", "summary", "empty_response") if c in cols]
            rows = conn.execute(f"SELECT {', '.join(wanted)} FROM cron_run_receipts").fetchall()
            sources_ok += 1
            for row in rows:
                run_at = _parse_timestamp(row[ts_col], default_tz)
                if run_at is None or not (period_start <= run_at <= period_end):
                    continue
                err = row["error_text"] if "error_text" in cols else (row["error"] if "error" in cols else None)
                summary = row["summary"] if "summary" in cols else None
                empty_flag = bool(row["empty_response"]) if "empty_response" in cols else False
                upsert(
                    str(row[job_col]),
                    run_at,
                    str(row["status"] or "") if "status" in cols else "",
                    error=str(err) if err else None,
                    summary=str(summary) if summary is not None else None,
                    empty_flag=empty_flag,
                    source="openclaw_db",
                )
        finally:
            conn.close()
    except Exception as error:
        unavailable.append({"source": "openclaw_db.cron_run_receipts", "reason": _safe_error(error)})

    # 3. cron_runs_dir/*.jsonl* (both .jsonl and .jsonl.migrated)
    cron_dir = Path(cfg["cron_runs_dir"])
    try:
        if not cron_dir.is_dir():
            raise FileNotFoundError(f"directory not found: {cron_dir.name}")
        files = [
            p for p in sorted(cron_dir.iterdir())
            if p.is_file() and (p.name.endswith(".jsonl") or ".jsonl." in p.name)
        ]
        sources_ok += 1
        for fpath in files:
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        if rec.get("action") is not None and rec.get("action") != "finished":
                            continue
                        job = rec.get("jobId") or rec.get("job") or fpath.name.split(".")[0]
                        run_at = _parse_timestamp(
                            rec.get("runAtMs") or rec.get("startedAtMs") or rec.get("run_at"),
                            default_tz,
                        )
                        if run_at is None or not (period_start <= run_at <= period_end):
                            continue
                        empty_flag = bool(rec.get("empty_response") or rec.get("emptyResponse"))
                        upsert(
                            str(job),
                            run_at,
                            str(rec.get("status") or ""),
                            error=str(rec["error"]) if rec.get("error") else None,
                            summary=str(rec["summary"]) if rec.get("summary") is not None else None,
                            empty_flag=empty_flag,
                            source="cron_jsonl",
                        )
            except OSError as error:
                unavailable.append({"source": f"cron_runs_dir:{fpath.name}", "reason": _safe_error(error)})
    except Exception as error:
        unavailable.append({"source": "cron_runs_dir", "reason": _safe_error(error)})

    if sources_ok == 0:
        return (
            {
                "status": "unavailable",
                "reason": unavailable[0]["reason"] if unavailable else "no cron sources available",
                "total": None,
                "failed": None,
                "empty": None,
                "ok": None,
            },
            unavailable,
        )

    failed = 0
    empty = 0
    ok = 0
    failed_by_job: dict[str, int] = {}
    empty_by_job: dict[str, int] = {}
    for entry in runs.values():
        cls = entry["class"]
        if cls == "failed":
            failed += 1
            failed_by_job[entry["job"]] = failed_by_job.get(entry["job"], 0) + 1
        elif cls == "empty":
            empty += 1
            empty_by_job[entry["job"]] = empty_by_job.get(entry["job"], 0) + 1
        else:
            ok += 1

    return (
        {
            "status": "partial" if unavailable else "ok",
            "total": len(runs),
            "ok": ok,
            "failed": failed,
            "empty": empty,
            "failed_by_job": dict(sorted(failed_by_job.items(), key=lambda kv: (-kv[1], kv[0]))),
            "empty_by_job": dict(sorted(empty_by_job.items(), key=lambda kv: (-kv[1], kv[0]))),
        },
        unavailable,
    )


def _collect_dispatches(
    store: Any,
    outcomes: dict[str, dict[str, Any]],
    period_start: float,
    period_end: float,
    outcomes_unavailable: list[dict[str, str]],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    unavailable: list[dict[str, str]] = []
    dispatches: dict[str, dict[str, Any]] = {
        sid: dict(rec) for sid, rec in outcomes.items() if rec["kind"] == "dispatch"
    }

    # Include dispatch.* operations from core.sqlite3 whose dispatch_id isn't already in deduplicated set
    try:
        rows = store.query(
            "SELECT id, kind, state, params, result, receipt, created_at, finished_at "
            "FROM operations WHERE kind LIKE 'dispatch.%' "
            "AND COALESCE(finished_at, created_at) >= ? AND COALESCE(finished_at, created_at) <= ?",
            (period_start, period_end),
        )
        for row in rows:
            params = loads(row["params"], {}) or {}
            res = loads(row["result"], {}) or {}
            dispatch_id = params.get("dispatch_id") or res.get("dispatch_id") or row["receipt"]
            sid = f"dispatch:{dispatch_id}" if dispatch_id else f"operation:{row['id']}"
            backend = (
                params.get("backend")
                or (row["kind"].split(".", 1)[1] if "." in str(row["kind"]) else None)
            )
            task_kind = params.get("task_kind")
            if res.get("interrupted"):
                outcome = "interrupted"
            else:
                outcome = _normalize_outcome(row["state"])
            op_rec = {
                "stable_id": sid,
                "kind": "dispatch",
                "outcome": outcome,
                "occurred_at": float(row["finished_at"] or row["created_at"]),
                "meta": {k: v for k, v in {
                    "dispatch_id": dispatch_id,
                    "backend": str(backend).lower() if backend else None,
                    "task_kind": task_kind,
                    "estimated_cost_usd": _parse_float(res.get("estimated_cost_usd")),
                }.items() if v is not None},
                "sources": ["operations"],
            }
            if sid in dispatches:
                dispatches[sid] = _merge_outcome(dispatches[sid], op_rec)
            else:
                dispatches[sid] = op_rec
    except Exception as error:
        unavailable.append({"source": "core_db.operations.dispatches", "reason": _safe_error(error)})

    total = len(dispatches)
    succeeded = 0
    failed = 0
    other = 0
    failed_by_outcome: dict[str, int] = {}
    by_backend: dict[str, dict[str, int]] = {}
    by_task_kind: dict[str, dict[str, int]] = {}

    for rec in dispatches.values():
        outcome = rec["outcome"]
        meta = rec.get("meta") or {}
        backend = str(meta.get("backend") or "unknown").lower()
        task_kind = str(meta.get("task_kind") or "unknown")
        is_failed = outcome in ("failed", "cancelled", "interrupted")
        if outcome == "succeeded":
            succeeded += 1
        elif is_failed:
            failed += 1
            failed_by_outcome[outcome] = failed_by_outcome.get(outcome, 0) + 1
        else:
            other += 1

        b_bucket = by_backend.setdefault(backend, {"total": 0, "succeeded": 0, "failed": 0})
        b_bucket["total"] += 1
        if outcome == "succeeded":
            b_bucket["succeeded"] += 1
        elif is_failed:
            b_bucket["failed"] += 1

        t_bucket = by_task_kind.setdefault(task_kind, {"total": 0, "succeeded": 0, "failed": 0})
        t_bucket["total"] += 1
        if outcome == "succeeded":
            t_bucket["succeeded"] += 1
        elif is_failed:
            t_bucket["failed"] += 1

    has_gap = bool(unavailable) or any(
        u["source"] in ("dispatches_dir", "reporting_records") for u in outcomes_unavailable
    )
    return (
        {
            "status": "partial" if has_gap else "ok",
            "total": total,
            "succeeded": succeeded,
            "failed": failed,
            "other": other,
            "failed_by_outcome": failed_by_outcome,
            "by_backend": by_backend,
            "by_task_kind": by_task_kind,
        },
        unavailable,
    )


def _collect_runs(
    outcomes: dict[str, dict[str, Any]],
    outcomes_unavailable: list[dict[str, str]],
) -> dict[str, Any]:
    def summarize(kind: str) -> dict[str, int]:
        bucket = {"total": 0, "succeeded": 0, "failed": 0, "other": 0}
        for rec in outcomes.values():
            if rec["kind"] != kind:
                continue
            bucket["total"] += 1
            if rec["outcome"] == "succeeded":
                bucket["succeeded"] += 1
            elif rec["outcome"] in ("failed", "cancelled", "interrupted"):
                bucket["failed"] += 1
            else:
                bucket["other"] += 1
        return bucket

    has_gap = any(
        u["source"] in ("butler_runs_dir", "bamberg_runs_dir", "reporting_records")
        for u in outcomes_unavailable
    )
    return {
        "status": "partial" if has_gap else "ok",
        "butler": summarize("butler_run"),
        "bamberg": summarize("bamberg_run"),
    }


def _collect_pending_approvals(store: Any, now: float) -> tuple[dict[str, Any], list[dict[str, str]]]:
    try:
        rows = store.query(
            "SELECT id, kind, created_at FROM operations WHERE state = 'awaiting_approval' ORDER BY created_at"
        )
    except Exception as error:
        reason = _safe_error(error)
        return (
            {"status": "unavailable", "reason": reason, "count": None, "oldest_age_hours": None, "by_kind": {}},
            [{"source": "core_db.pending_approvals", "reason": reason}],
        )

    by_kind: dict[str, int] = {}
    oldest: float | None = None
    op_ids: list[str] = []
    for row in rows:
        kind = str(row["kind"])
        by_kind[kind] = by_kind.get(kind, 0) + 1
        created = float(row["created_at"])
        if oldest is None or created < oldest:
            oldest = created
        if len(op_ids) < 10:
            op_ids.append(str(row["id"]))

    oldest_age_h = round(max(0.0, now - oldest) / 3600.0, 1) if oldest is not None else None
    return (
        {
            "status": "ok",
            "count": len(rows),
            "oldest_age_hours": oldest_age_h,
            "by_kind": dict(sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0]))),
            "operation_ids": op_ids,
        },
        [],
    )


def _collect_uncertain_operations(store: Any, now: float) -> tuple[dict[str, Any], list[dict[str, str]]]:
    try:
        op_rows = store.query(
            "SELECT id, kind, created_at FROM operations WHERE state = 'needs_reconciliation' ORDER BY created_at"
        )
        del_rows = store.query(
            "SELECT id, channel, created_at FROM deliveries WHERE state = 'uncertain' ORDER BY created_at"
        )
    except Exception as error:
        reason = _safe_error(error)
        return (
            {
                "status": "unavailable",
                "reason": reason,
                "operations_count": None,
                "deliveries_count": None,
                "total_count": None,
                "oldest_age_hours": None,
            },
            [{"source": "core_db.uncertain_operations", "reason": reason}],
        )

    ops_by_kind: dict[str, int] = {}
    del_by_channel: dict[str, int] = {}
    oldest: float | None = None
    op_ids: list[str] = []
    del_ids: list[str] = []

    for row in op_rows:
        kind = str(row["kind"])
        ops_by_kind[kind] = ops_by_kind.get(kind, 0) + 1
        created = float(row["created_at"])
        if oldest is None or created < oldest:
            oldest = created
        if len(op_ids) < 10:
            op_ids.append(str(row["id"]))

    for row in del_rows:
        ch = str(row["channel"])
        del_by_channel[ch] = del_by_channel.get(ch, 0) + 1
        created = float(row["created_at"])
        if oldest is None or created < oldest:
            oldest = created
        if len(del_ids) < 10:
            del_ids.append(str(row["id"]))

    oldest_age_h = round(max(0.0, now - oldest) / 3600.0, 1) if oldest is not None else None
    return (
        {
            "status": "ok",
            "operations_count": len(op_rows),
            "deliveries_count": len(del_rows),
            "total_count": len(op_rows) + len(del_rows),
            "oldest_age_hours": oldest_age_h,
            "operations_by_kind": ops_by_kind,
            "deliveries_by_channel": del_by_channel,
            "operation_ids": op_ids,
            "delivery_ids": del_ids,
        },
        [],
    )


def default_process_sampler() -> str:
    """Run ``/bin/ps -axo pid,rss,etime,command`` with a 5-second timeout."""
    result = subprocess.run(
        ["/bin/ps", "-axo", "pid,rss,etime,command"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    return result.stdout


def _match_process_label(command: str) -> str | None:
    for label, pattern in _PROCESS_MATCHERS:
        if pattern.search(command):
            return label
    return None


def _parse_ps_output(output: str) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 3)
        if len(parts) < 4:
            continue
        pid_s, rss_s, etime, cmd = parts
        if not pid_s.isdigit() or not rss_s.isdigit():
            continue
        label = _match_process_label(cmd)
        if label is None:
            continue
        matched.append({
            "label": label,
            "pid": int(pid_s),
            "rss_mb": round(int(rss_s) / 1024.0, 1),
            "uptime": etime.strip()[:32],
        })
    return matched


def _collect_processes(process_sampler: Callable[[], Any]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    try:
        raw = process_sampler()
        items: list[dict[str, Any]] = []
        if isinstance(raw, str):
            items = _parse_ps_output(raw)
        elif isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                cmd = str(entry.get("command") or "")
                label = entry.get("label") or (_match_process_label(cmd) if cmd else None)
                if not label:
                    continue
                pid = _parse_int(entry.get("pid"))
                rss_mb = _parse_float(entry.get("rss_mb"))
                if rss_mb is None and entry.get("rss_kb") is not None:
                    rss_kb = _parse_float(entry.get("rss_kb"))
                    rss_mb = round(rss_kb / 1024.0, 1) if rss_kb is not None else None
                if rss_mb is None and entry.get("rss") is not None:
                    rss_kb = _parse_float(entry.get("rss"))
                    rss_mb = round(rss_kb / 1024.0, 1) if rss_kb is not None else None
                uptime = str(entry.get("uptime") or entry.get("etime") or "unknown").strip()[:32]
                items.append({
                    "label": sanitize_report_text(str(label))[:40],
                    "pid": pid,
                    "rss_mb": round(rss_mb, 1) if rss_mb is not None else 0.0,
                    "uptime": sanitize_report_text(uptime),
                })
        else:
            raise TypeError(f"unexpected process_sampler return type: {type(raw).__name__}")
    except Exception as error:
        reason = _safe_error(error)
        return (
            {"status": "unavailable", "reason": reason, "processes": [], "total_rss_mb": None},
            [{"source": "processes", "reason": reason}],
        )

    items.sort(key=lambda item: (-float(item["rss_mb"]), str(item["label"])))
    total_rss = round(sum(float(item["rss_mb"]) for item in items), 1)
    return (
        {"status": "ok", "processes": items, "total_rss_mb": total_rss, "count": len(items)},
        [],
    )


# ── Model-Family Usage & Cost (I-6, DEC-004, DEC-009) ─────────────────────────

def _collect_models(
    cfg: dict[str, Any],
    outcomes: dict[str, dict[str, Any]],
    outcomes_availability: dict[str, bool],
    period_start: float,
    period_end: float,
    default_tz: dt.tzinfo,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    unavailable: list[dict[str, str]] = []
    families: dict[str, dict[str, Any]] = {}

    # ── 1. Read cost.jsonl (Claude & any other logged families) ──────────────
    cost_log_path = Path(cfg["cost_log"])
    cost_entries: list[dict[str, Any]] = []
    cost_log_ok = False
    try:
        if not cost_log_path.is_file():
            raise FileNotFoundError(f"cost log not found: {cost_log_path.name}")
        with open(cost_log_path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                ts = _parse_timestamp(rec.get("ts") or rec.get("timestamp"), default_tz)
                if ts is None or not (period_start <= ts <= period_end):
                    continue
                family = _model_family(rec.get("provider") or rec.get("source"), rec.get("model"))
                in_tok = _parse_int(rec.get("input_tokens")) or 0
                out_tok = _parse_int(rec.get("output_tokens")) or 0
                tot_tok = _parse_int(rec.get("total_tokens"))
                if tot_tok is None or tot_tok <= 0:
                    tot_tok = in_tok + out_tok
                usd = _parse_float(rec.get("estimated_usd"))
                cost_entries.append({
                    "ts": ts,
                    "family": family,
                    "provider": str(rec.get("provider") or "").lower(),
                    "source": str(rec.get("source") or "").lower(),
                    "job_kind": str(rec.get("job_kind") or ""),
                    "model": str(rec.get("model") or ""),
                    "dispatch_id": rec.get("dispatch_id"),
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "total_tokens": tot_tok,
                    "estimated_usd": usd,
                    "matched": False,
                })
        cost_log_ok = True
    except Exception as error:
        unavailable.append({"source": "cost_log", "reason": _safe_error(error)})

    # Aggregate cost.jsonl entries into non-Codex model families
    non_codex_buckets: dict[str, dict[str, Any]] = {
        "claude": {
            "runs": 0,
            "runs_with_tokens": 0,
            "runs_missing_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_usd": 0.0,
            "has_cost": False,
            "coverage_gaps": [],
        }
    }

    for entry in cost_entries:
        fam = entry["family"]
        if fam == "codex":
            continue  # Codex is accounted in its own Butler-owned collector below
        b = non_codex_buckets.setdefault(fam, {
            "runs": 0,
            "runs_with_tokens": 0,
            "runs_missing_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_usd": 0.0,
            "has_cost": False,
            "coverage_gaps": [],
        })
        b["runs"] += 1
        if entry["total_tokens"] > 0:
            b["runs_with_tokens"] += 1
            b["input_tokens"] += entry["input_tokens"]
            b["output_tokens"] += entry["output_tokens"]
            b["total_tokens"] += entry["total_tokens"]
        else:
            b["runs_missing_tokens"] += 1
        if entry["estimated_usd"] is not None:
            b["estimated_usd"] += entry["estimated_usd"]
            b["has_cost"] = True

    # Add deduplicated non-Codex dispatches NOT already present in cost.jsonl
    for rec in outcomes.values():
        if rec["kind"] != "dispatch":
            continue
        meta = rec.get("meta") or {}
        backend = meta.get("backend")
        model = meta.get("model")
        if not backend and not model:
            continue
        fam = _model_family(backend, model)
        if fam == "codex":
            continue

        dispatch_id = meta.get("dispatch_id") or rec["stable_id"].removeprefix("dispatch:")
        d_start = _parse_float(meta.get("started_at"))
        d_end = _parse_float(meta.get("finished_at")) or rec["occurred_at"]
        d_cost = _parse_float(meta.get("estimated_cost_usd"))
        d_in = _parse_int(meta.get("input_tokens")) or 0
        d_out = _parse_int(meta.get("output_tokens")) or 0
        d_tot = _parse_int(meta.get("total_tokens")) or (d_in + d_out)
        d_job_kind = f"dispatch:{meta.get('task_kind')}" if meta.get("task_kind") else ""

        # Check 1-to-1 match against unmatched cost.jsonl entries
        matched_entry = None
        for entry in cost_entries:
            if entry["matched"] or entry["family"] != fam:
                continue
            if entry["dispatch_id"] and entry["dispatch_id"] == dispatch_id:
                matched_entry = entry
                break
            near_end = abs(entry["ts"] - d_end) <= COST_DEDUP_WINDOW_S
            in_span = d_start is not None and (d_start - 5.0 <= entry["ts"] <= d_end + COST_DEDUP_WINDOW_S)
            if not (near_end or in_span):
                continue
            cost_match = (
                d_cost is not None
                and d_cost > 0
                and entry["estimated_usd"] is not None
                and abs(entry["estimated_usd"] - d_cost) < 1e-4
            )
            tok_match = d_out > 0 and entry["output_tokens"] == d_out
            kind_time_match = bool(d_job_kind) and entry["job_kind"] == d_job_kind and abs(entry["ts"] - d_end) <= 15.0
            if cost_match or tok_match or kind_time_match:
                matched_entry = entry
                break

        if matched_entry is not None:
            matched_entry["matched"] = True
            continue

        b = non_codex_buckets.setdefault(fam, {
            "runs": 0,
            "runs_with_tokens": 0,
            "runs_missing_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_usd": 0.0,
            "has_cost": False,
            "coverage_gaps": [],
        })
        b["runs"] += 1
        if d_tot > 0:
            b["runs_with_tokens"] += 1
            b["input_tokens"] += d_in
            b["output_tokens"] += d_out
            b["total_tokens"] += d_tot
        else:
            b["runs_missing_tokens"] += 1
        if d_cost is not None and d_cost > 0:
            b["estimated_usd"] += d_cost
            b["has_cost"] = True

    # Finalize non-Codex family entries
    dispatches_readable = outcomes_availability.get("dispatches_dir", False)
    for fam, b in non_codex_buckets.items():
        gaps = list(b["coverage_gaps"])
        if not cost_log_ok:
            gaps.append("cost.jsonl unavailable")
        if not dispatches_readable:
            gaps.append("dispatches directory unavailable")
        if b["runs_missing_tokens"] > 0:
            gaps.append(f"{b['runs_missing_tokens']} of {b['runs']} {fam} run(s) lacked token counts")

        if b["runs"] == 0:
            if cost_log_ok and dispatches_readable:
                usage_status = "observed_zero"
                cost_status = "estimate"
                est_usd: float | None = 0.0
            else:
                usage_status = "missing"
                cost_status = "unavailable"
                est_usd = None
        else:
            if b["runs_with_tokens"] == 0 and not b["has_cost"]:
                usage_status = "missing"
            elif b["runs_missing_tokens"] > 0 or not cost_log_ok or not dispatches_readable:
                usage_status = "incomplete"
            else:
                usage_status = "observed"
            if b["has_cost"] or cost_log_ok:
                cost_status = "estimate"
                est_usd = round(b["estimated_usd"], 4)
            else:
                cost_status = "unavailable"
                est_usd = None

        families[fam] = {
            "family": fam,
            "runs": b["runs"],
            "runs_with_tokens": b["runs_with_tokens"],
            "runs_missing_tokens": b["runs_missing_tokens"],
            "input_tokens": b["input_tokens"] if usage_status != "missing" else None,
            "output_tokens": b["output_tokens"] if usage_status != "missing" else None,
            "total_tokens": b["total_tokens"] if usage_status != "missing" else None,
            "estimated_usd": est_usd,
            "cost_status": cost_status,
            "cost_basis": "public-rate estimate" if cost_status == "estimate" else "unavailable",
            "usage_status": usage_status,
            "coverage_gaps": gaps,
        }

    # ── 2. Codex family: Butler-owned scope ONLY (DEC-004, DEC-009) ──────────
    codex_entry, codex_unavailable = _collect_codex_usage(
        cfg, outcomes, outcomes_availability, period_start, period_end, default_tz
    )
    unavailable.extend(codex_unavailable)
    families["codex"] = codex_entry

    # Aggregate coverage gaps cleanly
    all_gaps: list[str] = []
    for fam_entry in families.values():
        for gap in fam_entry.get("coverage_gaps") or []:
            if gap not in all_gaps:
                all_gaps.append(gap)

    return (
        {
            "status": "partial" if unavailable else "ok",
            "families": families,
            "coverage_gaps": all_gaps,
        },
        unavailable,
    )


def _collect_codex_usage(
    cfg: dict[str, Any],
    outcomes: dict[str, dict[str, Any]],
    outcomes_availability: dict[str, bool],
    period_start: float,
    period_end: float,
    default_tz: dt.tzinfo,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Collect observed usage for Butler-owned Codex runs only (DEC-004, DEC-009).

    Excludes personal interactive Codex Desktop / codex-tui threads in unrelated
    repositories. Always marks Codex cost as unavailable until a separate cost
    estimation requirement ships.
    """
    unavailable: list[dict[str, str]] = []
    codex_unavailable_sources: list[str] = []
    coverage_gaps: list[str] = []
    butler_workspaces = [str(p) for p in (cfg.get("butler_workspaces") or []) if p]

    # Source A: Deduplicated Butler Codex dispatches (retained folders + reporting_records)
    dispatch_runs: list[dict[str, Any]] = []
    if not outcomes_availability.get("dispatches_dir", False):
        codex_unavailable_sources.append("dispatches_dir")
        coverage_gaps.append("Butler dispatches directory unavailable")

    for rec in outcomes.values():
        if rec["kind"] != "dispatch":
            continue
        meta = rec.get("meta") or {}
        if _model_family(meta.get("backend"), meta.get("model")) != "codex":
            continue
        tot = _parse_int(meta.get("total_tokens"))
        in_tok = _parse_int(meta.get("input_tokens"))
        out_tok = _parse_int(meta.get("output_tokens"))
        if (tot is None or tot <= 0) and ((in_tok or 0) + (out_tok or 0) > 0):
            tot = (in_tok or 0) + (out_tok or 0)
        if tot is not None and tot <= 0:
            tot = None
        start_ts = _parse_float(meta.get("started_at")) or rec["occurred_at"]
        end_ts = _parse_float(meta.get("finished_at")) or rec["occurred_at"]
        if end_ts < start_ts:
            start_ts, end_ts = end_ts, start_ts
        dispatch_runs.append({
            "stable_id": rec["stable_id"],
            "start": start_ts,
            "end": end_ts,
            "total_tokens": tot,
            "input_tokens": in_tok if in_tok and in_tok > 0 else None,
            "output_tokens": out_tok if out_tok and out_tok > 0 else None,
            "matched_thread": False,
        })

    # Source B: Butler-workspace codex_exec threads in ~/.codex/state_5.sqlite (read-only)
    extra_thread_runs: list[dict[str, Any]] = []
    excluded_personal_threads = 0
    codex_db_path = Path(cfg["codex_db"])
    try:
        conn = _open_sqlite_ro(codex_db_path)
        try:
            cols = _table_columns(conn, "threads")
            if not cols:
                raise sqlite3.OperationalError("table threads not found")
            wanted = [
                c for c in ("id", "created_at", "updated_at", "created_at_ms", "updated_at_ms",
                            "source", "originator", "cwd", "tokens_used", "model_provider", "model")
                if c in cols
            ]
            rows = conn.execute(f"SELECT {', '.join(wanted)} FROM threads").fetchall()
            for row in rows:
                t_created = _parse_timestamp(
                    row["created_at_ms"] if "created_at_ms" in cols and row["created_at_ms"] else
                    (row["created_at"] if "created_at" in cols else None),
                    default_tz,
                )
                t_updated = _parse_timestamp(
                    row["updated_at_ms"] if "updated_at_ms" in cols and row["updated_at_ms"] else
                    (row["updated_at"] if "updated_at" in cols else None),
                    default_tz,
                )
                anchor = t_updated or t_created
                if anchor is None or not (period_start <= anchor <= period_end):
                    continue

                originator = str(row["originator"] or "").strip() if "originator" in cols else ""
                source = str(row["source"] or "").strip() if "source" in cols else ""
                cwd = str(row["cwd"] or "").strip() if "cwd" in cols else ""

                is_exec = (originator == "codex_exec") or (source == "exec")
                in_butler_ws = _is_under_workspace(cwd, butler_workspaces)
                if not (is_exec and in_butler_ws):
                    excluded_personal_threads += 1
                    continue

                t_start = t_created or anchor
                t_end = t_updated or anchor
                if t_end < t_start:
                    t_start, t_end = t_end, t_start
                tok = _parse_int(row["tokens_used"]) if "tokens_used" in cols else None
                if tok is not None and tok <= 0:
                    tok = None

                # Deduplicate 1-to-1 against Butler Codex dispatches by overlapping time span
                best_idx = None
                best_gap = float("inf")
                for idx, drun in enumerate(dispatch_runs):
                    if drun["matched_thread"]:
                        continue
                    overlaps = (
                        drun["start"] - CODEX_THREAD_OVERLAP_GRACE_S <= t_end
                        and t_start <= drun["end"] + CODEX_THREAD_OVERLAP_GRACE_S
                    )
                    if overlaps:
                        gap = abs(drun["end"] - t_end)
                        if gap < best_gap:
                            best_gap = gap
                            best_idx = idx
                if best_idx is not None:
                    dispatch_runs[best_idx]["matched_thread"] = True
                    # Enrich dispatch if stderr/result lacked tokens
                    if dispatch_runs[best_idx]["total_tokens"] is None and tok is not None:
                        dispatch_runs[best_idx]["total_tokens"] = tok
                else:
                    extra_thread_runs.append({"total_tokens": tok})
        finally:
            conn.close()
    except Exception as error:
        reason = _safe_error(error)
        codex_unavailable_sources.append("codex_db")
        unavailable.append({"source": "codex_db", "reason": reason})
        coverage_gaps.append(f"Codex local DB (state_5.sqlite) unavailable: {reason}")

    # Source C: OpenClaw Butler Codex sessions in openclaw-agent.sqlite (read-only)
    openclaw_codex_sessions: list[dict[str, Any]] = []
    unattributed_sessions = 0
    unattributed_acp_sessions = 0
    agent_db_path = Path(cfg["butler_agent_db"])
    try:
        conn = _open_sqlite_ro(agent_db_path)
        try:
            node_cols = _table_columns(conn, "session_nodes")
            win_cols = _table_columns(conn, "session_windows")
            if not node_cols and not win_cols:
                raise sqlite3.OperationalError("session_nodes and session_windows tables not found")

            sessions_by_key: dict[str, dict[str, Any]] = {}

            if node_cols:
                n_select = [c for c in ("session_key", "current_session_id", "updated_at", "entry_json") if c in node_cols]
                for row in conn.execute(f"SELECT {', '.join(n_select)} FROM session_nodes").fetchall():
                    updated = _parse_timestamp(row["updated_at"] if "updated_at" in node_cols else None, default_tz)
                    if updated is None or not (period_start <= updated <= period_end):
                        continue
                    skey = str(row["session_key"] or row["current_session_id"] or "")
                    entry: dict[str, Any] = {}
                    if "entry_json" in node_cols and row["entry_json"]:
                        try:
                            parsed = json.loads(row["entry_json"])
                            if isinstance(parsed, dict):
                                entry = parsed
                        except ValueError:
                            pass
                    sessions_by_key[skey] = {
                        "session_key": skey,
                        "provider": entry.get("modelProvider") or entry.get("provider"),
                        "model": entry.get("model"),
                        "input_tokens": _parse_int(entry.get("inputTokens")),
                        "output_tokens": _parse_int(entry.get("outputTokens")),
                        "total_tokens": _parse_int(entry.get("totalTokens")),
                        "acp_owned": bool(entry.get("acp") or "acp" in skey.lower()),
                    }

            if win_cols:
                w_select = [
                    c for c in ("session_key", "session_id", "updated_at", "acp_owned", "model_provider", "model")
                    if c in win_cols
                ]
                for row in conn.execute(f"SELECT {', '.join(w_select)} FROM session_windows").fetchall():
                    updated = _parse_timestamp(row["updated_at"] if "updated_at" in win_cols else None, default_tz)
                    if updated is None or not (period_start <= updated <= period_end):
                        continue
                    skey = str(row["session_key"] or row["session_id"] or "")
                    existing = sessions_by_key.setdefault(skey, {
                        "session_key": skey,
                        "provider": None,
                        "model": None,
                        "input_tokens": None,
                        "output_tokens": None,
                        "total_tokens": None,
                        "acp_owned": False,
                    })
                    if "acp_owned" in win_cols and row["acp_owned"]:
                        existing["acp_owned"] = True
                    if "model_provider" in win_cols and row["model_provider"] and not existing["provider"]:
                        existing["provider"] = row["model_provider"]
                    if "model" in win_cols and row["model"] and not existing["model"]:
                        existing["model"] = row["model"]

            for sess in sessions_by_key.values():
                provider = str(sess.get("provider") or "").strip().lower()
                model = str(sess.get("model") or "").strip().lower()
                tot = sess.get("total_tokens")
                in_tok = sess.get("input_tokens")
                out_tok = sess.get("output_tokens")
                if (tot is None or tot <= 0) and ((in_tok or 0) + (out_tok or 0) > 0):
                    tot = (in_tok or 0) + (out_tok or 0)
                if tot is not None and tot <= 0:
                    tot = None

                is_codex_session = (
                    "codex" in provider
                    or "codex" in model
                    or (provider == "openai" and (model.startswith(("gpt-", "o1", "o3", "o4")) or not model))
                )
                if is_codex_session:
                    openclaw_codex_sessions.append({
                        "total_tokens": tot,
                        "input_tokens": in_tok if in_tok and in_tok > 0 else None,
                        "output_tokens": out_tok if out_tok and out_tok > 0 else None,
                    })
                elif sess.get("acp_owned") or not provider:
                    unattributed_sessions += 1
                    if sess.get("acp_owned"):
                        unattributed_acp_sessions += 1
        finally:
            conn.close()
    except Exception as error:
        reason = _safe_error(error)
        codex_unavailable_sources.append("butler_agent_db")
        unavailable.append({"source": "butler_agent_db", "reason": reason})
        coverage_gaps.append(f"OpenClaw Butler agent DB unavailable: {reason}")

    # Also check openclaw.sqlite acp_sessions for Butler ACP sessions in window (supplementary gap detection)
    openclaw_path = Path(cfg["openclaw_db"])
    if openclaw_path.is_file():
        try:
            conn = _open_sqlite_ro(openclaw_path)
            try:
                acp_cols = _table_columns(conn, "acp_sessions")
                if acp_cols:
                    ts_col = "last_activity_at" if "last_activity_at" in acp_cols else (
                        "updated_at" if "updated_at" in acp_cols else None
                    )
                    if ts_col:
                        sel = [c for c in ("session_key", "agent", "backend", ts_col) if c in acp_cols]
                        acp_count = 0
                        for row in conn.execute(f"SELECT {', '.join(sel)} FROM acp_sessions").fetchall():
                            at = _parse_timestamp(row[ts_col], default_tz)
                            if at is None or not (period_start <= at <= period_end):
                                continue
                            agent = str(row["agent"] or "").lower() if "agent" in acp_cols else ""
                            skey = str(row["session_key"] or "").lower() if "session_key" in acp_cols else ""
                            if "butler" in agent or "butler" in skey:
                                acp_count += 1
                        if acp_count > 0:
                            unattributed_acp_sessions += acp_count
            finally:
                conn.close()
        except Exception:
            pass

    if unattributed_acp_sessions > 0:
        coverage_gaps.append(
            f"OpenClaw Butler ACP sessions lack per-turn Codex model/token attribution ({unattributed_acp_sessions} session(s))"
        )
    elif unattributed_sessions > 0:
        coverage_gaps.append(
            f"OpenClaw Butler sessions without modelProvider attribution ({unattributed_sessions} session(s) in window)"
        )

    # Combine all observed Butler-owned Codex runs
    all_runs = dispatch_runs + extra_thread_runs + openclaw_codex_sessions
    runs_total = len(all_runs)
    runs_with_tokens = sum(1 for r in all_runs if r.get("total_tokens") is not None and r["total_tokens"] > 0)
    runs_missing_tokens = runs_total - runs_with_tokens

    if runs_missing_tokens > 0:
        coverage_gaps.append(
            f"{runs_missing_tokens} of {runs_total} Butler Codex run(s) lacked token counts"
        )

    # Usage status strictly distinguishes observed vs observed_zero vs incomplete vs missing
    if runs_total == 0:
        if codex_unavailable_sources:
            usage_status = "missing"
            total_tokens: int | None = None
        else:
            usage_status = "observed_zero"
            total_tokens = 0
    else:
        if runs_with_tokens == 0:
            usage_status = "missing"
            total_tokens = None
        elif runs_missing_tokens > 0 or codex_unavailable_sources:
            usage_status = "incomplete"
            total_tokens = sum(int(r["total_tokens"]) for r in all_runs if r.get("total_tokens"))
        else:
            usage_status = "observed"
            total_tokens = sum(int(r["total_tokens"]) for r in all_runs if r.get("total_tokens"))

    in_vals = [int(r["input_tokens"]) for r in all_runs if r.get("input_tokens")]
    out_vals = [int(r["output_tokens"]) for r in all_runs if r.get("output_tokens")]

    codex_entry = {
        "family": "codex",
        "scope": "butler-owned",
        "runs": runs_total,
        "runs_with_tokens": runs_with_tokens,
        "runs_missing_tokens": runs_missing_tokens,
        "input_tokens": sum(in_vals) if in_vals else (0 if usage_status == "observed_zero" else None),
        "output_tokens": sum(out_vals) if out_vals else (0 if usage_status == "observed_zero" else None),
        "total_tokens": total_tokens,
        "usage_status": usage_status,
        "estimated_usd": None,  # DEC-004: cost estimation deferred
        "cost_status": "unavailable",
        "cost_basis": "unavailable",
        "cost_note": "unavailable (cost estimation deferred)",
        "sources": {
            "dispatches": len(dispatch_runs),
            "codex_exec_threads": len(extra_thread_runs),
            "openclaw_sessions": len(openclaw_codex_sessions),
            "excluded_non_butler_threads": excluded_personal_threads,
        },
        "coverage_gaps": coverage_gaps,
    }
    return codex_entry, unavailable


# ── Formatting: Butler Display Card & Owner Telegram Text (I-7) ───────────────

def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n… (truncated)"
    return text[: max(0, limit - len(suffix))].rstrip() + suffix


def _format_family_summary(fam: dict[str, Any]) -> str:
    name = fam.get("family", "other")
    scope = f" ({fam['scope']})" if fam.get("scope") else ""
    usage_status = fam.get("usage_status", "missing")
    usage_label = _USAGE_LABELS.get(usage_status, usage_status)
    runs = fam.get("runs", 0)

    if usage_status == "observed_zero":
        usage_part = "0 runs, 0 tokens (observed zero)"
    elif usage_status == "missing":
        usage_part = f"{runs} runs, tokens missing data" if runs else "usage missing data"
    else:
        tok = _format_tokens(fam.get("total_tokens"))
        extra = ""
        if fam.get("input_tokens") and fam.get("output_tokens"):
            extra = f" (in {_format_tokens(fam['input_tokens'])} / out {_format_tokens(fam['output_tokens'])})"
        missing_note = ""
        if fam.get("runs_missing_tokens"):
            missing_note = f", {fam['runs_missing_tokens']} without tokens"
        usage_part = f"{runs} runs, {tok} tokens{extra} [{usage_label}{missing_note}]"

    cost_status = fam.get("cost_status", "unavailable")
    if cost_status == "estimate" and fam.get("estimated_usd") is not None:
        cost_part = f"~${float(fam['estimated_usd']):.2f} (public-rate estimate)"
    else:
        note = fam.get("cost_note") or "unavailable"
        cost_part = f"cost: {note}"

    return f"{name.capitalize()}{scope}: {usage_part}; {cost_part}"


def _format_gateway_line(gw: dict[str, Any]) -> str:
    if gw.get("status") == "unavailable":
        return f"unavailable ({gw.get('reason', 'source unavailable')})"
    total = gw.get("total", 0)
    causes = gw.get("causes") or {}
    if not total:
        return "0 restarts"
    cause_parts = [f"{cause} ({cnt})" for cause, cnt in list(causes.items())[:6]]
    unknown = gw.get("unknown_causes", 0)
    suffix = f" [unknown causes: {unknown}]" if unknown and "unknown" not in causes else ""
    return f"{total} total — causes: {', '.join(cause_parts)}{suffix}"


def _format_disk_line(disk: dict[str, Any]) -> str:
    if disk.get("status") == "unavailable":
        return f"unavailable ({disk.get('reason', 'disk sampler failed')})"
    return (
        f"{disk['used_pct']:.1f}% used — "
        f"{_format_bytes(disk['used_bytes'])} / {_format_bytes(disk['total_bytes'])} "
        f"(free {_format_bytes(disk['free_bytes'])})"
    )


def _format_cron_line(cron: dict[str, Any]) -> str:
    if cron.get("status") == "unavailable":
        return f"unavailable ({cron.get('reason', 'source unavailable')})"
    return f"{cron['total']} total, {cron['failed']} failed, {cron['empty']} empty"


def _format_dispatches_line(disp: dict[str, Any]) -> str:
    if disp.get("status") == "unavailable":
        return f"unavailable ({disp.get('reason', 'source unavailable')})"
    base = f"{disp['total']} total, {disp['failed']} failed ({disp['succeeded']} ok)"
    by_backend = disp.get("by_backend") or {}
    if by_backend:
        parts = [f"{b}: {v['total']} ({v['failed']} failed)" for b, v in sorted(by_backend.items())]
        base += " — " + ", ".join(parts)
    return base


def _format_runs_line(runs: dict[str, Any]) -> str:
    butler = runs.get("butler") or {"total": 0, "succeeded": 0, "failed": 0}
    bamberg = runs.get("bamberg") or {"total": 0, "succeeded": 0, "failed": 0}
    return (
        f"Butler {butler['total']} ({butler['succeeded']} ok, {butler['failed']} failed); "
        f"Bamberg {bamberg['total']} ({bamberg['succeeded']} ok, {bamberg['failed']} failed)"
    )


def _format_approvals_line(approvals: dict[str, Any]) -> str:
    if approvals.get("status") == "unavailable":
        return f"unavailable ({approvals.get('reason', 'source unavailable')})"
    cnt = approvals.get("count", 0)
    if not cnt:
        return "0 pending"
    age = approvals.get("oldest_age_hours")
    age_s = f" (oldest {age:.1f}h)" if age is not None else ""
    by_kind = approvals.get("by_kind") or {}
    kinds = ", ".join(f"{k}: {v}" for k, v in list(by_kind.items())[:5])
    return f"{cnt} pending{age_s}" + (f" — {kinds}" if kinds else "")


def _format_uncertain_line(uncertain: dict[str, Any]) -> str:
    if uncertain.get("status") == "unavailable":
        return f"unavailable ({uncertain.get('reason', 'source unavailable')})"
    total = uncertain.get("total_count", 0)
    if not total:
        return "0 uncertain"
    age = uncertain.get("oldest_age_hours")
    age_s = f" (oldest {age:.1f}h)" if age is not None else ""
    return (
        f"{total} total{age_s} "
        f"({uncertain.get('operations_count', 0)} operations, {uncertain.get('deliveries_count', 0)} deliveries)"
    )


def render_display_card(report: dict[str, Any]) -> dict[str, Any]:
    """Render the weekly report as a Butler display card (CommonMark, <= 8,000 chars)."""
    period_label = str(report.get("period_label") or report.get("period_key") or "Weekly")
    period_key = str(report.get("period_key") or "")
    title = sanitize_report_text(f"Weekly Health & Cost · {period_key or period_label}")[:DISPLAY_TITLE_LIMIT]

    lines: list[str] = [
        f"**Period:** {period_label} (`{period_key}`)",
        "",
        "### System Health",
        f"- **Disk:** {_format_disk_line(report.get('disk') or {})}",
        f"- **Gateway restarts:** {_format_gateway_line(report.get('gateway_restarts') or {})}",
        f"- **Cron runs:** {_format_cron_line(report.get('cron_runs') or {})}",
        f"- **Dispatches:** {_format_dispatches_line(report.get('dispatches') or {})}",
        f"- **Runs:** {_format_runs_line(report.get('runs') or {})}",
        f"- **Pending approvals:** {_format_approvals_line(report.get('pending_approvals') or {})}",
        f"- **Uncertain operations:** {_format_uncertain_line(report.get('uncertain_operations') or {})}",
    ]

    # Long-running processes
    procs = report.get("processes") or {}
    lines.append("")
    lines.append("### Long-Running Processes")
    if procs.get("status") == "unavailable":
        lines.append(f"- Process memory: unavailable ({procs.get('reason', 'sampler failed')})")
    else:
        proc_list = procs.get("processes") or []
        if not proc_list:
            lines.append("- No matched long-running Butler/OpenClaw processes (0 MB)")
        else:
            lines.append(f"- Total matched RSS: **{procs.get('total_rss_mb', 0.0):.1f} MB** ({len(proc_list)} processes)")
            for item in proc_list[:12]:
                lines.append(
                    f"  - {item['label']} (pid {item.get('pid', '?')}): {float(item['rss_mb']):.1f} MB, up {item.get('uptime', '?')}"
                )

    # Model-family usage & cost
    models = report.get("models") or {}
    families = models.get("families") or {}
    lines.append("")
    lines.append("### Model Usage & Cost")
    if models.get("status") == "unavailable":
        lines.append(f"- Unavailable ({models.get('reason', 'collector failed')})")
    else:
        ordered_names = [n for n in ("claude", "codex") if n in families] + sorted(
            n for n in families if n not in ("claude", "codex")
        )
        for name in ordered_names:
            lines.append(f"- {_format_family_summary(families[name])}")

    # Coverage gaps
    gaps = report.get("coverage_gaps") or []
    if gaps:
        lines.append("")
        lines.append("### Coverage Gaps")
        for gap in gaps:
            lines.append(f"- {gap}")

    # Unavailable sources
    unavail = report.get("unavailable_sources") or []
    if unavail:
        lines.append("")
        lines.append("### Unavailable Sources")
        for item in unavail:
            lines.append(f"- {item.get('source', 'unknown')}: {item.get('reason', 'unavailable')}")

    markdown = _clip(sanitize_report_text("\n".join(lines)), DISPLAY_MARKDOWN_LIMIT)
    return {"kind": "text", "title": title, "markdown": markdown}


def render_telegram_text(report: dict[str, Any]) -> str:
    """Render the weekly report as plain text for owner Telegram (<= 4,000 chars, no markdown tables)."""
    period_label = str(report.get("period_label") or report.get("period_key") or "Weekly")
    period_key = str(report.get("period_key") or "")

    lines: list[str] = [
        f"Butler Weekly Health & Cost ({period_key})",
        f"Period: {period_label}",
        "",
        "System Health:",
        f"- Disk: {_format_disk_line(report.get('disk') or {})}",
        f"- Gateway restarts: {_format_gateway_line(report.get('gateway_restarts') or {})}",
        f"- Cron runs: {_format_cron_line(report.get('cron_runs') or {})}",
        f"- Dispatches: {_format_dispatches_line(report.get('dispatches') or {})}",
        f"- Runs: {_format_runs_line(report.get('runs') or {})}",
        f"- Pending approvals: {_format_approvals_line(report.get('pending_approvals') or {})}",
        f"- Uncertain operations: {_format_uncertain_line(report.get('uncertain_operations') or {})}",
    ]

    procs = report.get("processes") or {}
    lines.append("")
    lines.append("Long-Running Processes:")
    if procs.get("status") == "unavailable":
        lines.append(f"- unavailable ({procs.get('reason', 'sampler failed')})")
    else:
        proc_list = procs.get("processes") or []
        if not proc_list:
            lines.append("- None matched (0 MB)")
        else:
            lines.append(f"- Total matched RSS: {procs.get('total_rss_mb', 0.0):.1f} MB ({len(proc_list)} processes)")
            for item in proc_list[:10]:
                lines.append(
                    f"  * {item['label']} (pid {item.get('pid', '?')}): {float(item['rss_mb']):.1f} MB, up {item.get('uptime', '?')}"
                )

    models = report.get("models") or {}
    families = models.get("families") or {}
    lines.append("")
    lines.append("Model Usage & Cost:")
    if models.get("status") == "unavailable":
        lines.append(f"- unavailable ({models.get('reason', 'collector failed')})")
    else:
        ordered_names = [n for n in ("claude", "codex") if n in families] + sorted(
            n for n in families if n not in ("claude", "codex")
        )
        for name in ordered_names:
            lines.append(f"- {_format_family_summary(families[name])}")

    gaps = report.get("coverage_gaps") or []
    if gaps:
        lines.append("")
        lines.append("Coverage Gaps:")
        for gap in gaps:
            lines.append(f"- {gap}")

    unavail = report.get("unavailable_sources") or []
    if unavail:
        lines.append("")
        lines.append("Unavailable Sources:")
        for item in unavail:
            lines.append(f"- {item.get('source', 'unknown')}: {item.get('reason', 'unavailable')}")

    return _clip(sanitize_report_text("\n".join(lines)), TELEGRAM_TEXT_LIMIT)


# ── Service & Scheduling (DEC-008, I-7) ───────────────────────────────────────

class WeeklyReportService:
    """Generates, persists, schedules, and delivers weekly health & model-cost reports."""

    def __init__(
        self,
        store: Any,
        diagnostics: Any,
        config_provider: Any,
        *,
        present_display: Callable[..., dict[str, Any]] | None = None,
        send_telegram: Callable[..., Any] | None = None,
        process_sampler: Callable[[], Any] | None = None,
        disk_sampler: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.diagnostics = diagnostics
        self.config_provider = config_provider
        self.present_display = present_display
        self.send_telegram = send_telegram
        self.process_sampler = process_sampler or default_process_sampler
        self.disk_sampler = disk_sampler or shutil.disk_usage
        self.clock = clock

    def _config(self) -> dict[str, Any]:
        return _resolve_config(self.config_provider)

    def generate(
        self,
        *,
        now: float | None = None,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Collect all weekly health & model-cost sections, isolating any source failure."""
        cfg = self._config()
        now_ts = float(self.clock() if now is None else now)
        end_ts = float(now_ts if period_end is None else period_end)
        window_days = float(cfg.get("window_days", 7))
        start_ts = float(end_ts - window_days * 86400.0 if period_start is None else period_start)

        zone_name = str(cfg.get("zone") or "America/Chicago")
        tz = ZoneInfo(zone_name)
        end_local = dt.datetime.fromtimestamp(end_ts, tz)
        period_key = _week_key(end_local)
        period_label = _format_period_label(start_ts, end_ts, zone_name)

        unavailable_sources: list[dict[str, str]] = []

        def add_unavailable(items: list[dict[str, str]]) -> None:
            seen = {(u["source"], u["reason"]) for u in unavailable_sources}
            for item in items:
                pair = (item["source"], item["reason"])
                if pair not in seen:
                    unavailable_sources.append(item)
                    seen.add(pair)

        # Deduplicated outcomes shared across dispatches, runs, and model accounting
        try:
            outcomes, outcomes_avail, outcomes_unavail = _collect_outcomes(
                self.store, cfg, start_ts, end_ts, tz
            )
            add_unavailable(outcomes_unavail)
        except Exception as error:
            outcomes, outcomes_avail = {}, {}
            outcomes_unavail = [{"source": "outcomes", "reason": _safe_error(error)}]
            add_unavailable(outcomes_unavail)

        # Each section runs in its own try/except so no failure blocks the report
        try:
            disk_section, disk_unavail = _collect_disk(cfg, self.disk_sampler)
            add_unavailable(disk_unavail)
        except Exception as error:
            reason = _safe_error(error)
            disk_section = {"status": "unavailable", "reason": reason, "path": cfg.get("data_volume")}
            add_unavailable([{"source": "disk", "reason": reason}])

        try:
            gw_section, gw_unavail = _collect_gateway_restarts(self.store, cfg, start_ts, end_ts, tz)
            add_unavailable(gw_unavail)
        except Exception as error:
            reason = _safe_error(error)
            gw_section = {"status": "unavailable", "reason": reason, "total": None, "causes": {}, "unknown_causes": None}
            add_unavailable([{"source": "gateway_restarts", "reason": reason}])

        try:
            cron_section, cron_unavail = _collect_cron_runs(self.store, cfg, start_ts, end_ts, tz)
            add_unavailable(cron_unavail)
        except Exception as error:
            reason = _safe_error(error)
            cron_section = {"status": "unavailable", "reason": reason, "total": None, "failed": None, "empty": None}
            add_unavailable([{"source": "cron_runs", "reason": reason}])

        try:
            dispatches_section, disp_unavail = _collect_dispatches(
                self.store, outcomes, start_ts, end_ts, outcomes_unavail
            )
            add_unavailable(disp_unavail)
        except Exception as error:
            reason = _safe_error(error)
            dispatches_section = {"status": "unavailable", "reason": reason, "total": None, "failed": None}
            add_unavailable([{"source": "dispatches", "reason": reason}])

        try:
            runs_section = _collect_runs(outcomes, outcomes_unavail)
        except Exception as error:
            reason = _safe_error(error)
            runs_section = {"status": "unavailable", "reason": reason}
            add_unavailable([{"source": "runs", "reason": reason}])

        try:
            approvals_section, appr_unavail = _collect_pending_approvals(self.store, now_ts)
            add_unavailable(appr_unavail)
        except Exception as error:
            reason = _safe_error(error)
            approvals_section = {"status": "unavailable", "reason": reason, "count": None}
            add_unavailable([{"source": "pending_approvals", "reason": reason}])

        try:
            uncertain_section, unc_unavail = _collect_uncertain_operations(self.store, now_ts)
            add_unavailable(unc_unavail)
        except Exception as error:
            reason = _safe_error(error)
            uncertain_section = {"status": "unavailable", "reason": reason, "total_count": None}
            add_unavailable([{"source": "uncertain_operations", "reason": reason}])

        try:
            procs_section, procs_unavail = _collect_processes(self.process_sampler)
            add_unavailable(procs_unavail)
        except Exception as error:
            reason = _safe_error(error)
            procs_section = {"status": "unavailable", "reason": reason, "processes": [], "total_rss_mb": None}
            add_unavailable([{"source": "processes", "reason": reason}])

        try:
            models_section, models_unavail = _collect_models(
                cfg, outcomes, outcomes_avail, start_ts, end_ts, tz
            )
            add_unavailable(models_unavail)
        except Exception as error:
            reason = _safe_error(error)
            models_section = {"status": "unavailable", "reason": reason, "families": {}, "coverage_gaps": []}
            add_unavailable([{"source": "models", "reason": reason}])

        coverage_gaps = list(models_section.get("coverage_gaps") or [])

        return {
            "schema": 1,
            "period_key": period_key,
            "period_start": start_ts,
            "period_end": end_ts,
            "period_label": period_label,
            "zone": zone_name,
            "generated_at": now_ts,
            "disk": disk_section,
            "gateway_restarts": gw_section,
            "cron_runs": cron_section,
            "dispatches": dispatches_section,
            "runs": runs_section,
            "pending_approvals": approvals_section,
            "uncertain_operations": uncertain_section,
            "processes": procs_section,
            "models": models_section,
            "unavailable_sources": unavailable_sources,
            "coverage_gaps": coverage_gaps,
        }

    def deliver(
        self,
        report: dict[str, Any] | None = None,
        *,
        trigger: str = "scheduled",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Deliver one report for the exact same period to both Telegram and Butler display."""
        if report is None:
            report = self.generate(now=now)

        period_key = str(report["period_key"])
        telegram_key = (
            f"weekly-report:{period_key}"
            if trigger == "scheduled"
            else f"weekly-report:{period_key}:{trigger}:{int(report['generated_at'])}"
        )

        telegram_text = render_telegram_text(report)
        display_card = render_display_card(report)

        # 1. Deliver to owner Telegram (display failure must never block Telegram)
        if self.send_telegram is not None:
            try:
                res = self.send_telegram(telegram_text, key=telegram_key)
                if isinstance(res, dict) and res.get("ok") is False:
                    telegram_result = {
                        "sent": False,
                        "key": telegram_key,
                        "result": res,
                        "error": _safe_error(res.get("error") or res.get("reason") or "telegram rejected"),
                    }
                else:
                    telegram_result = {"sent": True, "key": telegram_key, "result": res, "error": None}
            except Exception as error:
                telegram_result = {
                    "sent": False,
                    "key": telegram_key,
                    "result": None,
                    "error": _safe_error(error),
                }
        else:
            telegram_result = {
                "sent": False,
                "key": telegram_key,
                "result": None,
                "error": "telegram sender not configured",
            }

        # 2. Present to Butler display (replaces previous card; errors caught cleanly)
        prev_card_id = self.store.meta("weekly_report_card_id")
        if self.present_display is not None:
            try:
                disp = self.present_display(display_card, replaces=prev_card_id)
                if isinstance(disp, dict):
                    shown = bool(disp.get("shown"))
                    card_id = disp.get("id") if shown and isinstance(disp.get("id"), str) else None
                    replaced = bool(disp.get("replaced")) if shown else False
                    err = None if shown else _safe_error(disp.get("error") or "display refused")
                else:
                    shown, card_id, replaced, err = False, None, False, "invalid display response"
                if shown and card_id:
                    self.store.set_meta("weekly_report_card_id", card_id)
                display_result = {"shown": shown, "id": card_id, "replaced": replaced, "error": err}
            except Exception as error:
                display_result = {"shown": False, "id": None, "replaced": False, "error": _safe_error(error)}
        else:
            display_result = {
                "shown": False,
                "id": None,
                "replaced": False,
                "error": "display presenter not configured",
            }

        # 3. Persist weekly report record & scheduled marker
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO weekly_reports("
                "  period_key, period_start, period_end, generated_at, "
                "  telegram_key, display_card_id, display_error, report"
                ") VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(period_key) DO UPDATE SET "
                "  period_start=excluded.period_start, period_end=excluded.period_end, "
                "  generated_at=excluded.generated_at, telegram_key=excluded.telegram_key, "
                "  display_card_id=excluded.display_card_id, display_error=excluded.display_error, "
                "  report=excluded.report",
                (
                    period_key,
                    float(report["period_start"]),
                    float(report["period_end"]),
                    float(report["generated_at"]),
                    telegram_key if telegram_result["sent"] else None,
                    display_result["id"],
                    display_result["error"],
                    dumps(report),
                ),
            )
            if trigger == "scheduled":
                db.execute(
                    "INSERT INTO meta VALUES('weekly_report_last_week', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (period_key,),
                )

        self.diagnostics.record(
            "weekly_report.delivered",
            {
                "period_key": period_key,
                "trigger": trigger,
                "telegram_sent": telegram_result["sent"],
                "display_shown": display_result["shown"],
                "display_error": display_result["error"],
                "unavailable_sources": len(report.get("unavailable_sources") or []),
            },
        )

        return {
            "period_key": period_key,
            "period_start": report["period_start"],
            "period_end": report["period_end"],
            "telegram": telegram_result,
            "display": display_result,
            "report": report,
        }

    def maybe_run(self) -> dict[str, Any] | None:
        """Deliver the scheduled weekly report on configured weekday/time (default Sunday 10:00 America/Chicago)."""
        cfg = self._config()
        if not cfg.get("enabled", True):
            return None
        now_ts = float(self.clock())
        zone = ZoneInfo(str(cfg.get("zone") or "America/Chicago"))
        local = dt.datetime.fromtimestamp(now_ts, zone)

        target_weekday = int(cfg.get("weekday", 6))
        if local.weekday() != target_weekday:
            return None

        time_str = str(cfg.get("time") or "10:00")
        parts = time_str.split(":")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            return None
        target_hour, target_minute = int(parts[0]), int(parts[1])
        if (local.hour, local.minute) < (target_hour, target_minute):
            return None

        week_key = _week_key(local)
        if self.store.meta("weekly_report_last_week") == week_key:
            return None
        existing = self.store.one(
            "SELECT telegram_key FROM weekly_reports WHERE period_key = ?",
            (week_key,),
        )
        if existing is not None and existing["telegram_key"] == f"weekly-report:{week_key}":
            return None
        return self.deliver(trigger="scheduled", now=now_ts)

    def latest(self) -> dict[str, Any] | None:
        rows = self.history(limit=1)
        return rows[0] if rows else None

    def history(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT period_key, period_start, period_end, generated_at, "
            "telegram_key, display_card_id, display_error, report "
            "FROM weekly_reports ORDER BY generated_at DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [
            {
                "period_key": row["period_key"],
                "period_start": row["period_start"],
                "period_end": row["period_end"],
                "generated_at": row["generated_at"],
                "telegram_key": row["telegram_key"],
                "display_card_id": row["display_card_id"],
                "display_error": row["display_error"],
                "report": loads(row["report"], {}),
            }
            for row in rows
        ]
