"""Dispatch — route a project task to the right backend.

Routing table (per Boris's choice 2026-05-26):
    architecture  → codex (gpt-6.1-sol)
    code          → claude opus 4.8
    review        → claude sonnet 5
    research      → codex (with opus 4.8 fallback when codex unavailable)
    documentation → codex
    tests         → claude sonnet 5
    video         → claude sonnet 5 (evidence-linked storyboard + local renderer)
    backburner    → claude opus 5.5, CONFINED (no shell, staging folder only) and SILENT

Two execution modes:

  1. SYNC (default) — `dispatch(...)` blocks until done, returns DispatchResult.
     Good for quick tasks (review of 1 file, doc tweak).

  2. ASYNC — `start_dispatch(...)` spawns detached, returns dispatch_id immediately.
     Butler can poll `status(id)` / `tail(id, n)` / `wait(id, timeout)`.
     Good for long tasks (architecture design, large refactor) — butler stays
     responsive, user can ask "как там?" any time.

State for async dispatches lives under state/dispatches/<id>/.

The butler agent calls this via Bash:
    # quick
    butler-dispatch code --project ~/github.com/X --prompt "..."
    # long-running
    ID=$(butler-dispatch start code --project ~/github.com/X --prompt "...")
    butler-dispatch status $ID
    butler-dispatch tail $ID 30
    butler-dispatch wait $ID 600
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Literal, Optional

from lib import cost as cost_mod

TaskKind = Literal["architecture", "code", "review", "research", "documentation", "tests", "curate", "classify", "news", "video", "backburner"]

_TELEGRAM_ID_RE = re.compile(r"-?[0-9]{5,20}")
_NVM_V22_RE = re.compile(r"^v22\.(\d+)(?:\.(\d+))?$")


def _valid_runtime_schema(value: object) -> bool:
    return value is None or (type(value) is int and value == 1)


def _load_runtime_config() -> dict:
    """Read shared ~/.local/share/butler-core/runtime.json (or BUTLER_RUNTIME_CONFIG) safely (BUG-043)."""
    override = os.environ.get("BUTLER_RUNTIME_CONFIG", "").strip()
    path = Path(override).expanduser() if override else (Path.home() / ".local/share/butler-core/runtime.json")
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not _valid_runtime_schema(data.get("schema")):
        return {}
    return data


def _normalize_node_bin(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    path = Path(text).expanduser()
    if not path.is_absolute():
        return ""
    if path.name == "node" or path.is_file():
        return str(path.parent)
    return str(path)


def _resolve_node_bin() -> str:
    """Resolve Node bin directory: BUTLER_NODE_BIN -> runtime.json -> NVM v22.* -> PATH/Homebrew."""
    override = _normalize_node_bin(os.environ.get("BUTLER_NODE_BIN"))
    if override:
        return override
    configured = _normalize_node_bin(_load_runtime_config().get("node_bin"))
    if configured and (Path(configured) / "node").is_file() and os.access(Path(configured) / "node", os.X_OK):
        return configured
    home = Path.home()
    nvm_root = home / ".nvm/versions/node"
    try:
        entries = list(nvm_root.iterdir())
    except OSError:
        entries = []
    v22: list[tuple[tuple[int, int], Path]] = []
    for entry in entries:
        match = _NVM_V22_RE.fullmatch(entry.name)
        if match and (entry / "bin/node").is_file() and os.access(entry / "bin/node", os.X_OK):
            v22.append(((int(match.group(1)), int(match.group(2) or 0)), entry / "bin"))
    if v22:
        v22.sort(key=lambda item: item[0], reverse=True)
        return str(v22[0][1])
    for candidate in (home / ".openclaw/tools/node/bin", home / ".nvm/current/bin"):
        if (candidate / "node").is_file() and os.access(candidate / "node", os.X_OK):
            return str(candidate)
    located = shutil.which("node")
    if located:
        return str(Path(located).parent)
    for candidate in (Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if (candidate / "node").is_file() and os.access(candidate / "node", os.X_OK):
            return str(candidate)
    return ""


def _parse_telegram_id(value: object) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    text = str(value).strip()
    if text.startswith("telegram:"):
        text = text.removeprefix("telegram:").strip()
    return text if _TELEGRAM_ID_RE.fullmatch(text) else ""


def _resolve_owner_telegram_id() -> str:
    """Resolve owner numeric Telegram id: BUTLER_OWNER_TELEGRAM_ID -> runtime.json -> openclaw.json."""
    override = _parse_telegram_id(os.environ.get("BUTLER_OWNER_TELEGRAM_ID"))
    if override:
        return override
    configured = _parse_telegram_id(_load_runtime_config().get("owner_telegram_id"))
    if configured:
        return configured
    oc_path = Path.home() / ".openclaw/openclaw.json"
    try:
        if oc_path.is_symlink() or not oc_path.is_file() or oc_path.stat().st_size > 2 * 1024 * 1024:
            return ""
        node: object = json.loads(oc_path.read_text(encoding="utf-8"))
        for key in ("channels", "telegram", "accounts", "butler"):
            if not isinstance(node, dict):
                return ""
            node = node.get(key)
        allow = node.get("allowFrom") if isinstance(node, dict) else None
        if isinstance(allow, list):
            ids = [parsed for item in allow if (parsed := _parse_telegram_id(item))]
            if len(ids) == 1:
                return ids[0]
    except (OSError, ValueError):
        pass
    return ""


def _owner_session_key() -> str:
    owner = _resolve_owner_telegram_id()
    return f"agent:butler:telegram:direct:{owner}" if owner else ""


CLAUDE_BIN = str(Path.home() / ".local" / "bin" / "claude")
# Node runtime for the openclaw CLI. Must match the Node the gateway itself runs on
# (launchd: ~/.nvm/versions/node/v22.*/bin/node, published via runtime.json). Do NOT use Homebrew node@24:
# it is linked against libsimdjson.33 and died on the 2026-10 simdjson upgrade
# (every dispatch wake exited -6 from 2026-10-10 to 2026-10-23).
NODE_BIN = _resolve_node_bin()
CODEX_BIN_CANDIDATES = [
    "/opt/homebrew/bin/codex",
    *([f"{NODE_BIN}/codex"] if NODE_BIN else []),
    "/Applications/ChatGPT.app/Contents/Resources/codex",
]
OPENCLAW_BIN = "/opt/homebrew/bin/openclaw"
WORKSPACE  = Path.home() / ".openclaw" / "workspace-butler"
DISPATCH_ROOT = WORKSPACE / "state" / "dispatches"

# ── Task-completion wake (autonomous continuation) ──────────────────
# On completion the monitor wakes the butler agent in its live DM session so it
# can react / continue the goal. Bounded by CHAIN_DEPTH_CAP to stop runaway
# dispatch→wake→dispatch loops. (Decisions: Boris 2026-05-30 — autonomous, all
# async tasks, silent in quiet hours.)
BUTLER_SESSION_KEY = _owner_session_key()
CHAIN_DEPTH_CAP = 20
QUIET_START_HOUR = 22   # 22:00 local (CT) — inclusive
QUIET_END_HOUR   = 8    # 08:00 local (CT) — exclusive

# Wake is BEST-EFFORT and non-blocking under contention (Boris 2026-05-30 fix):
#   * a single global lock means at most ONE wake runs at a time — concurrent
#     completions skip-fast instead of stacking long-blocking `openclaw agent`
#     processes against a busy butler session;
#   * a bounded timeout caps a busy-session wait at WAKE_TIMEOUT_SECONDS (was 920s,
#     which hung ~15 min when the butler ran a parallel pipeline).
# A skipped/failed wake is recorded to PENDING_WAKES so the butler can reconcile
# (the ✅ to Boris already went out via _notify).
WAKE_TIMEOUT_SECONDS = 180
WAKE_LOCK = WORKSPACE / "state" / "wake.lock"
PENDING_WAKES = WORKSPACE / "state" / "pending-wakes.jsonl"
# BUG-030: a dropped wake is replayed once while it is under REPLAY_MAX_AGE old (owner, 2026-11-10); what cannot be replayed
# is reported once. PENDING_WAKES stays append-only; what happened to each entry goes to WAKES_RESOLVED.
WAKES_RESOLVED = WORKSPACE / "state" / "pending-wakes-resolved.jsonl"
REPLAY_LOCK = WORKSPACE / "state" / "wake-replay.lock"
REPLAY_MAX_AGE = 24 * 3600
REPLAY_BATCH = 3
# BUG-043: where a failure of the status or wake path is written (it used to be swallowed).
WAKE_FAIL_LOG = Path.home() / ".openclaw" / "wrappers" / "locks" / "notify-failures.log"

# Per-kind default timeouts (seconds). Coding a multi-file feature can take well over
# 30 min, so `code`/`architecture` get generous budgets; quick reviews stay short.
# Override per-call with --timeout.
ROUTES: dict[str, dict] = {
    "architecture":  {"backend": "codex",  "model": "gpt-6.1-sol", "timeout": 3600},
    "code":          {"backend": "claude", "model": "claude-opus-4-8",  "timeout": 7200},
    "review":        {"backend": "claude", "model": "claude-sonnet-5",  "timeout": 1800},
    "research":      {"backend": "codex",  "model": "gpt-6.1-sol", "fallback": ("claude", "claude-opus-4-8"), "timeout": 2700},
    "documentation": {"backend": "codex",  "model": "gpt-6.1-sol", "timeout": 2400},
    "tests":         {"backend": "claude", "model": "claude-sonnet-5",  "timeout": 2700},
    # Research CURATOR (①, Boris 2026-05-30): reads the whole context and fills the
    # research queue. Opus 4.8 max (cron overrides --model claude-opus-4-8). Produces
    # NO report — its completion wake is acknowledged, not run through research-NOTIFY.
    "curate":        {"backend": "claude", "model": "claude-opus-4-8",  "timeout": 2700},
    # Inbox CLASSIFIER (Phase 3, Boris 2026-05-30): reads the message buffer and
    # auto-routes updates into the vault (People/Daily/Tasks/Interests/Research/…).
    # Opus 4.8 (cron overrides --model). Produces NO report — its completion wake is
    # acknowledged like `curate`, not run through research-NOTIFY.
    "classify":      {"backend": "claude", "model": "claude-opus-4-8",  "timeout": 2700},
    # News digest (Boris 2026-06-01): claude WebSearch → categorized digest → vault.
    # Moved off codex (gpt-5.5) which intermittently hit the app-server idle timeout
    # on long Perplexity searches. No report → completion wake is acknowledged.
    "news":          {"backend": "claude", "model": "claude-opus-4-8",  "timeout": 2400},
    # News/deep-research video story editor. It only authors a cited episode JSON
    # and calls the deterministic local renderer. Paid TTS/Veo remain separately
    # approval-gated inside butler-news-video.
    "video":         {"backend": "claude", "model": "claude-sonnet-5",  "timeout": 3600},
    # Back Burner researcher (feature butler-back-burner-researcher, owner 2026-10-27): improves a STAGING
    # COPY of one vault folder overnight (lib/backburner.py applies the checked result). CONFINED: no Bash,
    # only the listed tools, file tools limited to the working directory, no MCP, no permission prompt.
    # SILENT: the harness reports to Boris, so no status line or butler wake. Opus 5.5.
    # ai-settings.json may change the model of this route, never `tools` or `silent`.
    "backburner":    {"backend": "claude", "model": "claude-opus-5-5",  "timeout": 2700, "silent": True,
                      "tools": ["Read", "Edit", "Write", "Glob", "Grep", "WebSearch", "WebFetch"]},
}

DEFAULT_TIMEOUT = 1800

# BUG-018: the Claude CLI writes its final stream-json "result" and then may not exit (a background task of its own keeps
# it alive). 8 of 18 video dispatches since 2026-11-02 were recorded as failed by the one-hour timeout although that result
# was a success. A worker whose last record is a "result" and that stayed silent this long is finished and is ended; output
# after a result (a new turn started by a finished background task) resets the wait.
RESULT_IDLE_GRACE = 300
MONITOR_POLL = 5
TERMINATE_GRACE = 15


# BUTLER_OWNER_AI_SETTINGS — local Settings; existing cost guards remain below.
def _owner_ai_settings():
    path = WORKSPACE / "config/ai-settings.json"
    if not path.exists():
        return
    try:
        if path.is_symlink() or path.stat().st_size > 65536:
            raise ValueError()
        data = json.loads(path.read_text())
        approved = {(v["backend"], v["model"]) for v in ROUTES.values()}
        catalog_path = WORKSPACE / "config/model-catalog.json"
        if catalog_path.exists():
            import time as _owner_time
            import re as _owner_re
            if catalog_path.is_symlink() or catalog_path.stat().st_size > 1000000:
                raise ValueError()
            catalog = json.loads(catalog_path.read_text())
            if catalog.get("version") != 1:
                raise ValueError()
            legacy_approved = approved
            approved = set()
            for backend, provider in catalog.get("providers", {}).items():
                if backend not in {"claude", "codex"}:
                    continue
                if not provider.get("fetched_at"):
                    approved.update(pair for pair in legacy_approved if pair[0] == backend)
                    continue
                if not 0 <= _owner_time.time() - provider.get("fetched_at", 0) <= 604800:
                    continue
                for model in provider.get("models", []):
                    for name in [model.get("id"), *model.get("aliases", [])]:
                        if isinstance(name, str) and _owner_re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/\[\]-]{0,149}", name):
                            approved.add((backend, name))
        routes = data.get("routes", {})
        for kind, value in routes.items():
            if kind not in ROUTES or set(value) != {"backend", "model"} or (value["backend"], value["model"]) not in approved:
                raise ValueError()
        executables = data.get("executables", {})
        for backend, binary in executables.items():
            if backend not in {"claude", "codex"} or not isinstance(binary, str) or Path(binary).name != backend or not shutil.which(binary):
                raise ValueError()
        for kind, value in routes.items():
            ROUTES[kind] = {**ROUTES[kind], **value}
        global CLAUDE_BIN, CODEX_BIN_CANDIDATES
        CLAUDE_BIN = executables.get("claude", CLAUDE_BIN)
        if "codex" in executables:
            CODEX_BIN_CANDIDATES = [executables["codex"]]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise RuntimeError("Invalid owner Butler AI Settings; fix local configuration") from None

_owner_ai_settings()
# END BUTLER_OWNER_AI_SETTINGS



def _codex_bin() -> str:
    for candidate in CODEX_BIN_CANDIDATES:
        if shutil.which(candidate):
            return candidate
    found = shutil.which("codex")
    if found:
        return found
    raise RuntimeError(f"codex CLI not found; tried: {', '.join(CODEX_BIN_CANDIDATES)}")

ALLOWED_PROJECT_ROOTS = [
    "~/Projects",
    "~/github.com",
    "~/.openclaw/workspace-butler",
]


@dataclasses.dataclass
class DispatchResult:
    task_kind: str
    backend: str
    model: str
    project_path: str
    success: bool
    exit_code: int
    duration_sec: float
    stdout: str
    stderr: str
    estimated_cost_usd: Optional[float]
    audit_id: str
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    usage_status: str = "missing"
    usage_source: Optional[str] = None
    cost_status: str = "unavailable"


# ───────────────────────────────────────────────────────────────────
# Path safety
# ───────────────────────────────────────────────────────────────────
def _resolve_project_path(p: str) -> Path:
    target = Path(p).expanduser().resolve()
    for root in ALLOWED_PROJECT_ROOTS:
        try:
            target.relative_to(Path(root).expanduser().resolve())
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"project path {target} is outside allowed roots: {ALLOWED_PROJECT_ROOTS}")
    if not target.exists():
        raise ValueError(f"project path does not exist: {target}")
    if not target.is_dir():
        raise ValueError(f"project path is not a directory: {target}")
    return target


NOTIFY_PREAMBLE = """\
You are a dispatched worker. The dispatcher itself tells Boris in Telegram when this task ends (one line, success or
failure), so do NOT send start, progress or "done" messages of your own.

Call the shell command
  butler-notify "your text here"
only when
  - you are blocked and need a decision or an input from Boris: say exactly what you need, or
  - something critical happened that he must know before the task ends.
Keep it under 160 chars and send it once per issue.

────────────────────────────────────────
TASK:

"""

def _wrap_prompt(prompt: str) -> str:
    return NOTIFY_PREAMBLE + prompt


# Every butler-* CLI a worker calls (recall, people, task, daily, notify, ...) talks to butler-core over the Unix socket
# ~/.local/share/butler-core/core.sock. Codex's `workspace-write` seatbelt denies that connect(): PermissionError
# [Errno 1], so from 2026-10-28 on every Codex worker (classify, curate, news, research) could write nothing and left its
# inbox/queue untouched. A socket-only allowance (`permissions.*.network.unix_sockets`) is accepted by codex 0.167.0 but
# never reaches the macOS policy (openai/codex#25416); `network_access` is the switch that does (verified 2026-11-07 with a
# live `codex exec`: connect() fails without it, succeeds with it). The filesystem sandbox stays `workspace-write`.
# Owner approved this trade-off 2026-11-07: Claude workers already run unsandboxed (`bypassPermissions`).
CODEX_CORE_SOCKET_OVERRIDE = "sandbox_workspace_write.network_access=true"


def _build_command(backend: str, model: str, prompt: str, *, streaming: bool) -> list[str]:
    """Build the subprocess argv for a backend invocation."""
    prompt = _wrap_prompt(prompt)
    if backend == "claude":
        if not shutil.which(CLAUDE_BIN):
            raise RuntimeError(f"claude CLI not found at {CLAUDE_BIN}")
        # stream-json for async (so output.log fills line-by-line); json for sync (parse usage)
        out_fmt = "stream-json" if streaming else "json"
        cmd = [CLAUDE_BIN, "-p", prompt, "--model", model,
               "--output-format", out_fmt,
               "--permission-mode", "bypassPermissions"]
        if streaming:
            cmd += ["--include-partial-messages", "--verbose"]
        return cmd
    elif backend == "codex":
        return [
            _codex_bin(),
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "workspace-write",
            "-c",
            CODEX_CORE_SOCKET_OVERRIDE,
            "-m",
            model,
            prompt,
        ]
    else:
        raise ValueError(f"unknown backend: {backend}")


def _check_confined(task_kind: Optional[str], backend: str) -> None:
    """A route with `tools` is confined by claude's own flags; no other backend can honour that."""
    if ROUTES.get(task_kind or "", {}).get("tools") and backend != "claude":
        raise ValueError(f"route {task_kind} is confined and runs only on claude, not {backend}")


def _confined_command(task_kind: str, backend: str, model: str, prompt: str, *, streaming: bool) -> list[str]:
    """argv for a CONFINED route: claude --restricted (no Bash or other code-running tool, file tools limited
    to the working directory, user/project settings ignored), exactly the listed tools, no MCP servers, and
    nothing may prompt. The prompt is passed bare: the worker has no shell to call butler-notify from."""
    _check_confined(task_kind, backend)
    if not shutil.which(CLAUDE_BIN):
        raise RuntimeError(f"claude CLI not found at {CLAUDE_BIN}")
    tools = ",".join(ROUTES[task_kind]["tools"])
    out_fmt = "stream-json" if streaming else "json"
    cmd = [CLAUDE_BIN, "-p", prompt, "--model", model,
           "--output-format", out_fmt,
           "--restricted", "--tools", tools, "--allowedTools", tools,
           "--strict-mcp-config", "--permission-mode", "acceptEdits", "--permission-prompts", "none"]
    if streaming:
        cmd += ["--include-partial-messages", "--verbose"]
    return cmd


def _command(task_kind: Optional[str], backend: str, model: str, prompt: str, *, streaming: bool) -> list[str]:
    """argv for a task. Only a route with `tools` is built differently; every other route goes through
    `_build_command` with exactly the arguments it always had."""
    if ROUTES.get(task_kind or "", {}).get("tools"):
        return _confined_command(task_kind, backend, model, prompt, streaming=streaming)
    return _build_command(backend, model, prompt, streaming=streaming)


def _model_key(backend: str, model: str) -> str:
    if backend == "claude":
        # Explicit IDs pass through; bare aliases resolve to the pinned generation
        # (Boris 2026-07-20: sonnet → Sonnet 5, opus → Opus 4.8 with 1M context).
        aliases = {"opus": "claude-opus-4-8", "sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"}
        return f"anthropic/{aliases.get(model, model)}"
    return f"openai/{model}"


_CODEX_TOKENS_USED_RE = re.compile(
    r"\btokens used(?:\s*:\s*|\s+)(\d{1,3}(?:,\d{3})+|\d+)(?!(?:\.\d|[\d,]))",
    re.IGNORECASE,
)


def _non_negative_int(value: object) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _parse_codex_json_usage(text: str) -> Optional[dict[str, Optional[int]]]:
    for raw_line in reversed(text.splitlines()):
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "turn.completed":
            continue
        usage = event.get("usage")
        if not isinstance(usage, dict):
            continue
        in_tokens = _non_negative_int(usage.get("input_tokens"))
        out_tokens = _non_negative_int(usage.get("output_tokens"))
        total_tokens = _non_negative_int(usage.get("total_tokens"))
        if total_tokens is None:
            if in_tokens is None and out_tokens is None:
                continue
            total_tokens = (in_tokens or 0) + (out_tokens or 0)
        return {
            "total_tokens": total_tokens,
            "input_tokens": in_tokens,
            "output_tokens": out_tokens,
        }
    return None


def _extract_codex_usage(text: str) -> Optional[dict[str, Optional[int]]]:
    """Extract observed Codex token usage from CLI stderr/output text.

    Prefers the last `tokens used` line emitted by `codex exec` and falls back
    to structured Codex JSON event lines (`turn.completed` with `usage`).
    Returns None when no usage data was emitted (never defaults missing to 0).
    """
    if not isinstance(text, str) or not text:
        return None
    last_match = None
    for match in _CODEX_TOKENS_USED_RE.finditer(text):
        last_match = match
    if last_match is not None:
        return {
            "total_tokens": int(last_match.group(1).replace(",", "")),
            "input_tokens": None,
            "output_tokens": None,
        }
    return _parse_codex_json_usage(text)


def extract_codex_tokens(text: str) -> Optional[int]:
    """Extract total observed Codex tokens from text, or None if absent."""
    parsed = _extract_codex_usage(text)
    return parsed["total_tokens"] if parsed is not None else None


def _collect_codex_usage(
    stderr_text: str,
    output_text: str,
) -> tuple[Optional[dict[str, Optional[int]]], Optional[str]]:
    """Extract Codex usage from stderr first, falling back to stdout/output."""
    parsed = _extract_codex_usage(stderr_text)
    if parsed is not None:
        return parsed, "codex_stderr"
    parsed = _extract_codex_usage(output_text)
    if parsed is not None:
        return parsed, "codex_output"
    return None, None


# ───────────────────────────────────────────────────────────────────
# SYNC dispatch
# ───────────────────────────────────────────────────────────────────
def dispatch(
    task_kind: str,
    project_path: str,
    prompt: str,
    *,
    backend_override: Optional[str] = None,
    model_override: Optional[str] = None,
    timeout: Optional[int] = None,
) -> DispatchResult:
    if task_kind not in ROUTES:
        raise ValueError(f"unknown task_kind: {task_kind}. Valid: {sorted(ROUTES.keys())}")
    cwd = _resolve_project_path(project_path)
    route = ROUTES[task_kind]
    if timeout is None:
        timeout = route.get("timeout", DEFAULT_TIMEOUT)
    backend = backend_override or route["backend"]
    model   = model_override   or route["model"]

    started = time.time()
    cmd = _command(task_kind, backend, model, prompt, streaming=False)
    # Backend auth hygiene (mirror of start_dispatch): force codex onto Boris's
    # logged-in ChatGPT subscription at ~/.codex and drop any stale OPENAI_API_KEY
    # inherited from the login shell, so a dispatched `codex exec` never falls back
    # to per-token API billing. Harmless for the claude backend.
    run_env = os.environ.copy()
    run_env["CODEX_HOME"] = os.path.expanduser("~/.codex")
    run_env.pop("OPENAI_API_KEY", None)
    # NO API KEYS (Boris hard rule 2026-05-30): the claude backend must run on the
    # logged-in Claude Code subscription (OAuth), never a per-token API key. Mirrors
    # the gateway's cliBackends.claude-cli.clearEnv. Harmless for codex.
    run_env.pop("ANTHROPIC_API_KEY", None)
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=run_env)
        exit_code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return DispatchResult(task_kind=task_kind, backend=backend, model=model,
                              project_path=str(cwd), success=False, exit_code=-1,
                              duration_sec=timeout, stdout="", stderr=f"timeout after {timeout}s",
                              estimated_cost_usd=None if backend == "codex" else 0.0,
                              audit_id="",
                              input_tokens=None if backend == "codex" else 0,
                              output_tokens=None if backend == "codex" else 0,
                              total_tokens=None,
                              usage_status="missing",
                              usage_source=None,
                              cost_status="unavailable")
    except RuntimeError as e:
        # Backend binary missing — try fallback if defined
        fb = route.get("fallback")
        if fb and not backend_override:
            backend, model = fb
            sys.stderr.write(f"{e}; falling back to {backend}/{model}\n")
            cmd = _command(task_kind, backend, model, prompt, streaming=False)
            proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=run_env)
            exit_code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        else:
            raise

    duration = time.time() - started
    text_out = stdout
    if backend == "codex":
        codex_usage, usage_source = _collect_codex_usage(stderr, stdout)
        observed_tokens = codex_usage["total_tokens"] if codex_usage is not None else None
        input_tokens = codex_usage["input_tokens"] if codex_usage is not None else None
        output_tokens = codex_usage["output_tokens"] if codex_usage is not None else None
        total_tokens = observed_tokens
        usage_status = "observed" if observed_tokens is not None else "missing"
        cost_status = "unavailable"
        estimated_cost_usd: Optional[float] = None
    else:
        # Parse usage from claude JSON output
        usage: dict = {}
        if backend == "claude":
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    raw_usage = parsed.get("usage")
                    usage = raw_usage if isinstance(raw_usage, dict) else {}
                    text_out = parsed.get("result", stdout)
            except (json.JSONDecodeError, AttributeError):
                pass
        est = cost_mod.estimate(backend, _model_key(backend, model),
                                usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0),
                                usage.get("output_tokens", 0))
        if usage:
            cost_mod.log(est, job_kind=f"dispatch:{task_kind}", project_id=cwd.name,
                         source=f"dispatch:{backend}")
        estimated_cost_usd = est.estimated_usd
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        total_tokens = (
            int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0)
            + int(usage.get("output_tokens") or 0)
        ) if usage else None
        usage_status = "observed" if usage else "missing"
        usage_source = "claude_json" if (backend == "claude" and usage) else None
        cost_status = "estimate" if estimated_cost_usd > 0 else ("unavailable" if not usage else "estimate")

    return DispatchResult(task_kind=task_kind, backend=backend, model=model,
                          project_path=str(cwd), success=(exit_code == 0), exit_code=exit_code,
                          duration_sec=duration, stdout=text_out, stderr=stderr,
                          estimated_cost_usd=estimated_cost_usd,
                          audit_id=f"dispatch-{int(started)}",
                          input_tokens=input_tokens,
                          output_tokens=output_tokens,
                          total_tokens=total_tokens,
                          usage_status=usage_status,
                          usage_source=usage_source,
                          cost_status=cost_status)


# ───────────────────────────────────────────────────────────────────
# ASYNC dispatch (background + status polling)
# ───────────────────────────────────────────────────────────────────
def _dispatch_dir(dispatch_id: str) -> Path:
    return DISPATCH_ROOT / dispatch_id


DISPATCH_ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}")
# A monitor that has not recorded its pid this long after start is treated as gone.
START_GRACE_SECONDS = 120
CANCELLED_EXIT = -15


def new_dispatch_id() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def _derived_status(meta: dict, result: Optional[dict], alive: bool) -> str:
    """What the job really is: a monitor that died without a result is `interrupted`,
    never `running` forever."""
    if result is not None:
        code = result.get("exit_code")
        return "done" if code == 0 else "cancelled" if code == CANCELLED_EXIT else "failed"
    if alive:
        return "running"
    if meta.get("status") != "running":
        return meta.get("status") or "unknown"
    if not meta.get("monitor_pid") and time.time() - meta.get("started_at_ts", 0) < START_GRACE_SECONDS:
        return "running"
    return "interrupted"


def start_dispatch(
    task_kind: str,
    project_path: str,
    prompt: str,
    *,
    backend_override: Optional[str] = None,
    model_override: Optional[str] = None,
    timeout: Optional[int] = None,
    dispatch_id: Optional[str] = None,
) -> str:
    """Spawn dispatch detached. Returns dispatch_id immediately. State at state/dispatches/<id>/.
    timeout=None → use the per-kind default from ROUTES (e.g. code=7200s, review=1800s).
    dispatch_id is given by butler-core, which records the operation before it starts."""
    if task_kind not in ROUTES:
        raise ValueError(f"unknown task_kind: {task_kind}. Valid: {sorted(ROUTES.keys())}")
    cwd = _resolve_project_path(project_path)
    route = ROUTES[task_kind]
    if timeout is None:
        timeout = route.get("timeout", DEFAULT_TIMEOUT)
    backend = backend_override or route["backend"]
    model   = model_override   or route["model"]
    _check_confined(task_kind, backend)

    if dispatch_id is None:
        dispatch_id = new_dispatch_id()
    elif not DISPATCH_ID_RE.fullmatch(dispatch_id):
        raise ValueError("invalid dispatch id")
    d = _dispatch_dir(dispatch_id)
    if d.exists():
        raise ValueError(f"dispatch {dispatch_id} already exists")
    d.mkdir(parents=True, exist_ok=True)
    (d / "output.log").touch()
    (d / "stderr.log").touch()

    # Chain depth: 0 for a dispatch Boris/butler starts fresh; the butler advances it
    # by prefixing `BUTLER_CHAIN_DEPTH=<n>` when it dispatches a follow-up after a wake.
    try:
        chain_depth = max(0, int(os.environ.get("BUTLER_CHAIN_DEPTH", "0")))
    except ValueError:
        chain_depth = 0

    meta = {
        "dispatch_id": dispatch_id,
        "task_kind": task_kind,
        "backend": backend,
        "model": model,
        "project_path": str(cwd),
        "prompt": prompt,
        "timeout": timeout,
        "chain_depth": chain_depth,
        "started_at": dt.datetime.now().isoformat(timespec="seconds"),
        "started_at_ts": int(time.time()),
        "status": "running",
        "monitor_pid": None,
    }
    (d / "meta.json").write_text(json.dumps(meta, indent=2))

    # Spawn the monitor as a detached subprocess.
    # Pass BUTLER_NOTIFY_* so worker can post status updates to user's TG via butler-notify CLI.
    monitor_cmd = [sys.executable, "-m", "lib.dispatch", "_monitor", dispatch_id]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    owner_target = env.get("BUTLER_NOTIFY_TARGET") or _resolve_owner_telegram_id()
    if owner_target:
        env["BUTLER_NOTIFY_TARGET"] = owner_target
    env["BUTLER_NOTIFY_ACCOUNT"] = env.get("BUTLER_NOTIFY_ACCOUNT", "butler")
    env["BUTLER_NOTIFY_PREFIX"]  = f"[{task_kind}:{dispatch_id[-6:]}]"
    env["PATH"] = f"{WORKSPACE}/bin:" + env.get("PATH", "")
    # codex auth: the gateway sets CODEX_HOME to an agent-specific dir with no auth.json,
    # so a dispatched `codex exec` gets 401. Force codex to use Boris's logged-in ChatGPT
    # credentials at ~/.codex. Stale OPENAI_API_KEY also causes 401 → drop it.
    env["CODEX_HOME"] = os.path.expanduser("~/.codex")
    env.pop("OPENAI_API_KEY", None)
    # NO API KEYS (Boris hard rule 2026-05-30): claude backend on OAuth subscription only.
    env.pop("ANTHROPIC_API_KEY", None)
    proc = subprocess.Popen(
        monitor_cmd, cwd=str(WORKSPACE),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, env=env,
    )
    meta["monitor_pid"] = proc.pid
    (d / "meta.json").write_text(json.dumps(meta, indent=2))
    return dispatch_id


def _notify(msg: str) -> None:
    """Best-effort: post status update to user's TG. Never raises; a notice that could not go out is logged (BUG-043)."""
    try:
        done = subprocess.run(
            [str(WORKSPACE / "bin" / "butler-notify"), msg],
            timeout=10, check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if done.returncode:
            _log_wake_failure(WAKE_FAIL_LOG, f"status notice not sent: butler-notify exit {done.returncode}")
    except Exception as e:  # noqa: BLE001 — best-effort, but never silent
        _log_wake_failure(WAKE_FAIL_LOG, f"status notice not sent: {e.__class__.__name__}: {e}")


def _in_quiet_hours() -> bool:
    """True during local quiet hours (22:00–08:00 CT). Wake still fires, but silently."""
    h = dt.datetime.now().hour
    return h >= QUIET_START_HOUR or h < QUIET_END_HOUR


def _output_summary(d: Path, backend: str, limit: int = 400) -> str:
    """Short human summary of what the worker produced, for the wake message.
    For claude stream-json, prefer the final `result` text; else tail of output.log."""
    out = d / "output.log"
    if not out.exists():
        return ""
    try:
        text = out.read_text()
    except Exception:
        return ""
    if backend == "claude":
        for line in reversed(text.splitlines()):
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("type") == "result" and isinstance(e.get("result"), str):
                text = e["result"]
                break
    text = " ".join(text.split())  # collapse whitespace/newlines
    return text[-limit:] if len(text) > limit else text


def _wake_butler(dispatch_id: str, meta: dict, exit_code: int, chain_depth: int, *,
                 record: bool = True, note: str = "") -> str:
    """Best-effort: wake the butler agent in its live DM session with the completion
    event so it can react / continue the goal autonomously. NEVER raises — a failed
    wake is logged, not propagated to the worker. Mirrors butler-notify's retry policy.

    Returns what happened: "sent", "busy" (another wake in flight), "failed" (the gateway CLI exited non-zero),
    "timeout" (it may still have delivered) or "crash". A failed wake is recorded for replay (BUG-030) unless
    ``record`` is False, which is how the replay itself calls this; ``note`` is put in front of the message.

    Daytime: `--deliver` so the butler's reply pings Boris.
    Quiet hours: no `--deliver` (no ping); butler is told to surface anything via the
    always-silent butler-notify.
    """
    proj = Path(meta["project_path"]).name
    kind = meta["task_kind"]
    backend, model = meta["backend"], meta["model"]
    ok = exit_code == 0
    status_word = "OK" if ok else f"FAIL(exit={exit_code})"
    summary = _output_summary(_dispatch_dir(dispatch_id), backend) or "(no output captured)"
    quiet = _in_quiet_hours()
    next_depth = chain_depth + 1
    at_cap = next_depth > CHAIN_DEPTH_CAP

    lines = [
        f"[task-done] dispatch {dispatch_id} — {kind} via {backend}/{model} on {proj}: {status_word}.",
        f"Summary: {summary}",
        f"Chain depth {chain_depth}/{CHAIN_DEPTH_CAP}.",
        "Autonomous continuation is ON: assess this result and take the next step toward "
        "the original goal. Full output: `butler-dispatch tail " + dispatch_id + " 80`.",
        "When you dispatch the next step, prefix it with "
        f"`BUTLER_CHAIN_DEPTH={next_depth}` so the chain counter advances.",
        "HARD LIMITS (unchanged): deploy / push / delete / secrets / $0.10+ direct API "
        'spend still require Boris\'s explicit "да".',
    ]
    denials = meta.get("denials")
    if denials:
        lines.append(
            f"⚠ Access was denied {denials['count']} time(s) during this run"
            + (f" ({', '.join(denials['paths'])})" if denials["paths"] else "")
            + f". The status {status_word} is the worker's own and does not prove the requested effect happened "
            "(a denied write is lost, a denied probe is harmless): verify the effect itself (note written, file changed, "
            "queue emptied) before you report success to Boris."
        )
    if at_cap:
        lines.append(
            f"⛔ CHAIN CAP REACHED ({CHAIN_DEPTH_CAP}): do NOT dispatch further. "
            "Summarize where the chain stands and ask Boris how to proceed."
        )
    if quiet:
        lines.append(
            "Quiet hours (22:00–08:00): do NOT expect auto-delivery. If you must surface "
            "something to Boris, use `butler-notify` (silent). Otherwise just continue the work."
        )
    if note:
        lines.insert(0, note)
    message = "\n".join(lines)

    fail_log = WAKE_FAIL_LOG
    session_key = BUTLER_SESSION_KEY or _owner_session_key()
    if not session_key:
        if record:
            _record_pending_wake(dispatch_id, kind, exit_code, "owner Telegram id not configured")
        _log_wake_failure(fail_log, f"wake of {dispatch_id} skipped: owner Telegram id not configured")
        return "failed"

    cmd = [OPENCLAW_BIN, "agent", "--session-key", session_key,
           "--message", message, "--timeout", str(WAKE_TIMEOUT_SECONDS)]
    if not quiet:
        cmd.append("--deliver")

    env = os.environ.copy()
    node_bin = NODE_BIN or _resolve_node_bin()
    if node_bin:
        env["PATH"] = f"{node_bin}:" + env.get("PATH", "")

    # Single global wake lock — NON-BLOCKING. If another wake is already running
    # (butler session busy), skip-fast and record for catch-up rather than stacking
    # a long-blocking `openclaw agent` against the busy session. The bounded
    # --timeout caps any single wait at WAKE_TIMEOUT_SECONDS.
    WAKE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = open(WAKE_LOCK, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        if record:
            _record_pending_wake(dispatch_id, kind, exit_code, "skipped: another wake in flight (butler busy)")
        _log_wake_failure(fail_log, f"skipped {dispatch_id}: another wake in flight")
        lock_fh.close()
        return "busy"
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=WAKE_TIMEOUT_SECONDS + 15, env=env)
        if proc.returncode == 0:
            return "sent"
        out = (proc.stdout or "") + (proc.stderr or "")
        if record:
            _record_pending_wake(dispatch_id, kind, exit_code, f"wake exit {proc.returncode}")
        _log_wake_failure(fail_log, f"non-transient (exit {proc.returncode}) for {dispatch_id}: {out.strip()[-200:]}")
        return "failed"
    except subprocess.TimeoutExpired:
        if record:
            _record_pending_wake(dispatch_id, kind, exit_code, "timeout (butler busy)")
        _log_wake_failure(fail_log, f"timeout waking butler for {dispatch_id} after {WAKE_TIMEOUT_SECONDS}s")
        return "timeout"
    except Exception as e:  # noqa: BLE001 — best-effort, never propagate
        if record:
            _record_pending_wake(dispatch_id, kind, exit_code, f"crash: {e}")
        _log_wake_failure(fail_log, f"crash waking butler for {dispatch_id}: {e}")
        return "crash"
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        except OSError:
            pass                     # closing the file releases the lock anyway
        lock_fh.close()


def _record_pending_wake(dispatch_id: str, kind: str, exit_code: int, reason: str) -> None:
    """Append a dropped/failed wake to the catch-up log; replay_pending_wakes() reads it (BUG-030).
    Best-effort and never raises, but a wake that cannot even be recorded is logged (BUG-043)."""
    try:
        PENDING_WAKES.parent.mkdir(parents=True, exist_ok=True)
        with PENDING_WAKES.open("a") as f:
            f.write(json.dumps({
                "dispatch_id": dispatch_id, "task_kind": kind, "exit_code": exit_code,
                "reason": reason, "at": dt.datetime.now().isoformat(timespec="seconds"),
            }, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        _log_wake_failure(WAKE_FAIL_LOG, f"could not record the pending wake for {dispatch_id} ({reason}): {e}")


def _log_wake_failure(fail_log: Path, msg: str) -> None:
    try:
        fail_log.parent.mkdir(parents=True, exist_ok=True)
        with fail_log.open("a") as f:
            f.write(f"[{dt.datetime.now().strftime('%H:%M:%S')}] wake: {msg}\n")
    except Exception as e:  # noqa: BLE001 — the log itself is unwritable: say so where the monitor's stderr goes
        try:
            sys.stderr.write(f"[wake-log unavailable: {e}] {msg}\n")
        except Exception:  # noqa: BLE001
            pass


# ── BUG-030: replay of dropped wakes ───────────────────────────────
def _wake_class(reason: str) -> str:
    """"definite": nothing can have reached the butler, one retry is safe. "unknown": it may have been delivered (a timeout)
    or the reason is not one this code knows, so it is reported and never replayed blindly."""
    text = (reason or "").strip().lower()
    return "definite" if text.startswith(("wake exit", "skipped:", "crash:")) else "unknown"


def _wake_key(entry: dict) -> str:
    return f"{entry.get('dispatch_id')}|{entry.get('at')}|{entry.get('reason')}"


def _read_jsonl(path: Path) -> list[dict]:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _resolve_wake(entry: dict, outcome: str) -> None:
    with WAKES_RESOLVED.open("a") as f:
        f.write(json.dumps({"key": _wake_key(entry), "dispatch_id": entry.get("dispatch_id"), "outcome": outcome,
                            "at": dt.datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")


def replay_pending_wakes(*, now: Optional[float] = None) -> dict:
    """Owner's rule (2026-11-10): retry a failed wake once if it is under 24 h old; report the rest.

    * a definite failure (non-zero exit, skipped because another wake was running, crash) under a day old is sent again,
      at most REPLAY_BATCH per run, once: a second failure is reported, never retried;
    * a timeout may already have delivered the wake and is reported, not replayed; so is anything older than a day and
      anything whose dispatch record is gone;
    * one summary notice lists what was not replayed; nothing to report means nothing is said;
    * a busy gateway leaves the entry open for the next run; two runs at once cannot send an entry twice.
    PENDING_WAKES is never rewritten; WAKES_RESOLVED records what became of each entry."""
    now = time.time() if now is None else now
    summary: dict = {"replayed": 0, "busy": False,
                     "reported": {"stale": 0, "unknown": 0, "failed_again": 0, "no_record": 0}}
    REPLAY_LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = open(REPLAY_LOCK, "w")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            summary["busy"] = True
            return summary
        done = {row.get("key") for row in _read_jsonl(WAKES_RESOLVED)}
        ids: list[str] = []
        for entry in _read_jsonl(PENDING_WAKES):
            if _wake_key(entry) in done:
                continue
            ident = str(entry.get("dispatch_id") or "")
            try:
                age = now - dt.datetime.fromisoformat(str(entry.get("at"))).timestamp()
            except ValueError:
                age = float("inf")
            bucket = None
            if age > REPLAY_MAX_AGE:
                bucket = "stale"
            elif _wake_class(str(entry.get("reason"))) != "definite":
                bucket = "unknown"
            elif not DISPATCH_ID_RE.fullmatch(ident) or not (_dispatch_dir(ident) / "meta.json").is_file():
                bucket = "no_record"
            elif summary["replayed"] >= REPLAY_BATCH:
                continue                                          # stays open for the next run
            else:
                try:
                    meta = json.loads((_dispatch_dir(ident) / "meta.json").read_text())
                except (OSError, ValueError):
                    bucket = "no_record"
                else:
                    outcome = _wake_butler(
                        ident, meta, int(entry.get("exit_code") or 0), int(meta.get("chain_depth", 0)), record=False,
                        note=f"[replayed wake] The first delivery of this completion failed ({entry.get('reason')}); "
                             "this is the one late retry.")
                    if outcome == "busy":
                        break                                     # the butler is busy: try again on the next run
                    if outcome == "sent":
                        summary["replayed"] += 1
                        _resolve_wake(entry, "replayed")
                        continue
                    bucket = "failed_again"
            summary["reported"][bucket] += 1
            ids.append(ident[-6:] or "?")
            _resolve_wake(entry, f"reported:{bucket}")
        reported = summary["reported"]
        if any(reported.values()):
            parts = [f"{reported[name]} {label}" for name, label in (
                ("stale", "older than 24 h"), ("unknown", "delivery unknown (timeout)"),
                ("failed_again", "failed again"), ("no_record", "dispatch record gone")) if reported[name]]
            _notify(f"⚠ Dropped butler wakes: {summary['replayed']} replayed; not replayed: {', '.join(parts)}. "
                    f"Ids: {', '.join(ids[:5])}{', …' if len(ids) > 5 else ''}.")
        return summary
    finally:
        lock_fh.close()


def _final_result(log: Path) -> Optional[dict]:
    """The last stream-json record of ``log`` when it is a ``result`` and the worker has written nothing since.

    A record that is still being written does not parse and so counts as "not a result yet"."""
    try:
        if time.time() - log.stat().st_mtime < RESULT_IDLE_GRACE:
            return None
        with open(log, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 262144))
            lines = f.read().splitlines()
    except OSError:
        return None
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return None
    try:
        record = json.loads(lines[-1])
    except ValueError:
        return None
    return record if isinstance(record, dict) and record.get("type") == "result" else None


# BUG-041: 67 dispatches since 2026-11-10 ended `done` with "PermissionError: [Errno 1] Operation not permitted" in the
# worker's stderr, and nothing recorded what had been refused. The worker's own exit status stays what it reported (the denial
# may be a probe it recovered from, e.g. a chmod on a rule file), so the evidence is recorded beside it and shown to the owner
# and to the butler, who is told to verify the effect. Only the shapes that name a refused operation count: source code the
# worker echoed ("except (..., PermissionError):") and the phrase alone do not.
DENIAL_PATH_LIMIT = 5
DENIAL_STATUS_PATHS = 2
DENIAL_SHAPES = (
    re.compile(r"PermissionError: \[Errno \d+\] [^:]+: '(?P<path>[^']+)'"),
    re.compile(r"PermissionError: \[Errno \d+\]"),
    re.compile(r"(?P<path>(?:/|~)[^\s'\":]+)'?: (?:Operation not permitted|Permission denied)\s*$"),
)


def _mask_path(raw: str) -> str:
    """A path safe to show in a status line: the home folder is `~`, long digit runs are hidden, the length is bounded."""
    path = raw.replace(str(Path.home()), "~")
    path = re.sub(r"/Users/[^/\s]+", "~", path)
    path = re.sub(r"(?<!\d)\d{7,}(?!\d)", lambda m: "####" + m.group(0)[-3:], path)
    return path[:120]


def _denial_of(line: str) -> Optional[str]:
    """None when ``line`` is not a refused operation; otherwise the masked path it names ("" when it names none)."""
    if "PermissionError" not in line and "not permitted" not in line and "Permission denied" not in line:
        return None
    for shape in DENIAL_SHAPES:
        found = shape.search(line)
        if found:
            return _mask_path(found.groupdict().get("path") or "")
    return None


def _scan_denials(log: Path) -> Optional[dict]:
    """``{"count": n, "paths": [up to five distinct masked paths]}`` for the refused operations in ``log``, else None."""
    count, paths = 0, []
    try:
        with open(log, errors="replace") as f:
            for line in f:
                found = _denial_of(line)
                if found is None:
                    continue
                count += 1
                if found and found not in paths and len(paths) < DENIAL_PATH_LIMIT:
                    paths.append(found)
    except OSError:
        return None
    return {"count": count, "paths": paths} if count else None


def _denial_note(denials: Optional[dict], *, limit: int = DENIAL_STATUS_PATHS) -> str:
    """Owner-facing fragment: ``⚠ 2 access denials (~/a.md, ~/b.md, …)``; empty when nothing was refused."""
    if not denials:
        return ""
    count = denials["count"]
    shown = denials["paths"][:limit]
    where = f" ({', '.join(shown)}{', …' if len(denials['paths']) > limit else ''})" if shown else ""
    return f"⚠ {count} access denial{'' if count == 1 else 's'}{where}"


def _end_worker(proc: subprocess.Popen, *, politely: bool) -> None:
    """Stop a worker the monitor gave up on. ``politely``: SIGTERM first, SIGKILL if it ignores it."""
    if politely:
        proc.terminate()
        try:
            proc.wait(timeout=TERMINATE_GRACE)
            return
        except subprocess.TimeoutExpired:
            pass
    proc.kill()
    proc.wait()


def _monitor(dispatch_id: str) -> int:
    """Run inside the detached process. Executes the backend, streams to output.log,
    writes result.json on completion. Updates meta.json status. Notifies TG at boundaries."""
    d = _dispatch_dir(dispatch_id)
    meta = json.loads((d / "meta.json").read_text())
    backend, model = meta["backend"], meta["model"]
    # A silent route (Back Burner) leaves reporting to its harness: no status lines, no butler wake.
    silent = bool(ROUTES.get(meta["task_kind"], {}).get("silent"))
    say = (lambda _message: None) if silent else _notify
    wake = (lambda *_args: None) if silent else _wake_butler
    try:
        cmd = _command(meta["task_kind"], backend, model, meta["prompt"], streaming=True)
    except Exception as e:
        (d / "stderr.log").write_text(f"[monitor] command setup failed: {e}\n")
        result = {
            "exit_code": -2,
            "duration_sec": 0,
            "finished_at": dt.datetime.now().isoformat(timespec="seconds"),
            "finished_at_ts": int(time.time()),
            "estimated_cost_usd": None if backend == "codex" else 0.0,
            "input_tokens": None if backend == "codex" else 0,
            "output_tokens": None if backend == "codex" else 0,
            "total_tokens": None,
            "usage_status": "missing",
            "usage_source": None,
            "cost_status": "unavailable",
        }
        (d / "result.json").write_text(json.dumps(result, indent=2))
        meta["status"] = "failed"
        meta["finished_at"] = result["finished_at"]
        (d / "meta.json").write_text(json.dumps(meta, indent=2))
        say(f"❌ {meta['task_kind']} ({dispatch_id[-6:]}) — setup failed: {e}")
        wake(dispatch_id, meta, -2, int(meta.get("chain_depth", 0)))
        return 0
    started = time.time()
    # BUG-038: one status line per dispatch, sent when it ends. There is no start line (the one who started the dispatch
    # knows), and a timeout or crash is part of the end line instead of a message of its own.
    problem: Optional[str] = None

    try:
        with open(d / "output.log", "w") as fout, open(d / "stderr.log", "w") as ferr:
            proc = subprocess.Popen(cmd, cwd=meta["project_path"], stdout=fout, stderr=ferr)
            limit = meta.get("timeout", 1800)
            deadline = time.monotonic() + limit
            while True:
                try:
                    exit_code = proc.wait(timeout=MONITOR_POLL)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() >= deadline:
                    _end_worker(proc, politely=False)
                    ferr.write(f"\n[monitor] timeout after {limit}s\n")
                    exit_code = -1
                    problem = f"timeout after {limit}s"
                    break
                final = _final_result(d / "output.log")
                if final is not None:
                    _end_worker(proc, politely=True)
                    finished = final.get("subtype") == "success" and not final.get("is_error")
                    exit_code = 0 if finished else 1
                    ferr.write(f"\n[monitor] the worker wrote its final result ({final.get('subtype')}) and stayed silent for "
                               f"{RESULT_IDLE_GRACE}s without exiting; ended by the monitor, outcome taken from the result\n")
                    break
    except Exception as e:
        (d / "stderr.log").write_text(f"[monitor] crash: {e}")
        exit_code = -2
        problem = f"monitor crashed: {e}"

    duration = time.time() - started
    if backend == "codex":
        try:
            stderr_text = (d / "stderr.log").read_text(errors="replace") if (d / "stderr.log").exists() else ""
        except Exception as e:  # noqa: BLE001 — the run's usage is lost for this run, say so (BUG-043)
            _log_wake_failure(WAKE_FAIL_LOG, f"usage of {dispatch_id} not read (stderr): {e.__class__.__name__}: {e}")
            stderr_text = ""
        try:
            output_text = (d / "output.log").read_text(errors="replace") if (d / "output.log").exists() else ""
        except Exception as e:  # noqa: BLE001 — the run's usage is lost for this run, say so (BUG-043)
            _log_wake_failure(WAKE_FAIL_LOG, f"usage of {dispatch_id} not read (output): {e.__class__.__name__}: {e}")
            output_text = ""
        codex_usage, usage_source = _collect_codex_usage(stderr_text, output_text)
        observed_tokens = codex_usage["total_tokens"] if codex_usage is not None else None
        estimated_cost_usd: Optional[float] = None
        result = {
            "exit_code": exit_code,
            "duration_sec": round(duration, 2),
            "finished_at": dt.datetime.now().isoformat(timespec="seconds"),
            "finished_at_ts": int(time.time()),
            "estimated_cost_usd": None,
            "input_tokens": codex_usage["input_tokens"] if codex_usage is not None else None,
            "output_tokens": codex_usage["output_tokens"] if codex_usage is not None else None,
            "total_tokens": observed_tokens,
            "usage_status": "observed" if observed_tokens is not None else "missing",
            "usage_source": usage_source,
            "cost_status": "unavailable",
        }
    else:
        # Try to extract usage if backend=claude & last event in stream-json has usage
        usage = {}
        reported_cost = None
        if backend == "claude":
            try:
                for line in reversed((d / "output.log").read_text().splitlines()):
                    try:
                        e = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if e.get("type") == "result" and "usage" in e:
                        usage = e["usage"]
                        reported_cost = e.get("total_cost_usd")
                        break
            except Exception as e:  # noqa: BLE001 — the run's cost is lost for this run, say so (BUG-043)
                _log_wake_failure(WAKE_FAIL_LOG, f"usage of {dispatch_id} not read: {e.__class__.__name__}: {e}")
        est = cost_mod.estimate(backend, _model_key(backend, model),
                                usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0),
                                usage.get("output_tokens", 0))
        # The price table lags the model lineup (Sonnet 5 and Opus 4.8 are not in it, so every run read $0.00): the CLI's own
        # figure for the run is the better number when it reports one.
        if isinstance(reported_cost, (int, float)) and reported_cost > 0:
            est = dataclasses.replace(est, estimated_usd=round(float(reported_cost), 6))
        if usage:
            cost_mod.log(est, job_kind=f"dispatch:{meta['task_kind']}",
                         project_id=Path(meta["project_path"]).name,
                         source=f"dispatch:{backend}")
        est_cost = est.estimated_usd
        estimated_cost_usd = est_cost
        total_tokens = (
            int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0)
            + int(usage.get("output_tokens") or 0)
        ) if usage else None
        result = {
            "exit_code": exit_code,
            "duration_sec": round(duration, 2),
            "finished_at": dt.datetime.now().isoformat(timespec="seconds"),
            "finished_at_ts": int(time.time()),
            "estimated_cost_usd": est_cost,
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "total_tokens": total_tokens,
            "usage_status": "observed" if usage else "missing",
            "usage_source": "claude_stream_json" if (backend == "claude" and usage) else None,
            "cost_status": "estimate" if est_cost > 0 else ("unavailable" if not usage else "estimate"),
        }
    denials = _scan_denials(d / "stderr.log")        # BUG-041: evidence beside the worker's own status, never instead of it
    if denials:
        result["denials"] = denials
        meta["denials"] = denials
    (d / "result.json").write_text(json.dumps(result, indent=2))

    meta["status"] = "done" if exit_code == 0 else "failed"
    meta["finished_at"] = result["finished_at"]
    (d / "meta.json").write_text(json.dumps(meta, indent=2))

    # Final notification with summary (factual line to Boris — always silent)
    cost_str = f" ~${estimated_cost_usd:.2f}" if estimated_cost_usd else ""
    denial_str = f" — {_denial_note(denials)}" if denials else ""
    if exit_code == 0:
        say(f"✅ {meta['task_kind']} ({dispatch_id[-6:]}) done in {duration:.0f}s{cost_str}{denial_str}")
    else:
        say(f"❌ {meta['task_kind']} ({dispatch_id[-6:]}) FAILED — {problem or f'exit {exit_code}'} "
            f"after {duration:.0f}s{cost_str}{denial_str}")

    # Wake the butler agent so it reacts / continues the goal autonomously.
    # Best-effort, bounded by CHAIN_DEPTH_CAP. Never affects the worker's exit.
    chain_depth = int(meta.get("chain_depth", 0))
    if wake(dispatch_id, meta, exit_code, chain_depth) == "sent":
        # The butler session answers, so this is the moment to send the wakes that were dropped earlier (BUG-030).
        try:
            replay_pending_wakes()
        except Exception as e:  # noqa: BLE001 — never affects the worker's exit
            _log_wake_failure(WAKE_FAIL_LOG, f"replay of pending wakes failed: {e.__class__.__name__}: {e}")
    return 0


def status(dispatch_id: str) -> dict:
    d = _dispatch_dir(dispatch_id)
    if not d.exists():
        raise FileNotFoundError(f"no dispatch: {dispatch_id}")
    meta = json.loads((d / "meta.json").read_text())
    out_log = d / "output.log"
    err_log = d / "stderr.log"
    result_file = d / "result.json"

    out_lines = sum(1 for _ in out_log.open()) if out_log.exists() else 0
    err_lines = sum(1 for _ in err_log.open()) if err_log.exists() else 0

    # Process alive?
    alive = False
    mpid = meta.get("monitor_pid")
    if mpid:
        try:
            os.kill(mpid, 0)
            alive = True
        except (ProcessLookupError, PermissionError):
            alive = False

    result = json.loads(result_file.read_text()) if result_file.exists() else None
    meta["status"] = _derived_status(meta, result, alive)

    elapsed = (result["finished_at_ts"] - meta["started_at_ts"]) if result else (int(time.time()) - meta["started_at_ts"])
    return {
        "dispatch_id": dispatch_id,
        "task_kind": meta["task_kind"],
        "backend": meta["backend"],
        "model": meta["model"],
        "project_path": meta["project_path"],
        "status": meta["status"],
        "alive": alive,
        "elapsed_sec": elapsed,
        "output_lines": out_lines,
        "stderr_lines": err_lines,
        "started_at": meta["started_at"],
        "result": result,
    }


def tail(dispatch_id: str, n: int = 20, *, stream: str = "output") -> str:
    d = _dispatch_dir(dispatch_id)
    f = d / ("output.log" if stream == "output" else "stderr.log")
    if not f.exists():
        return ""
    lines = f.read_text().splitlines()
    return "\n".join(lines[-n:])


def wait(dispatch_id: str, timeout: int = 600, poll_interval: float = 2.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = status(dispatch_id)
        if s["status"] in ("done", "failed", "cancelled", "interrupted"):
            return s
        time.sleep(poll_interval)
    s = status(dispatch_id)
    s["wait_timeout"] = True
    return s


def list_recent(n: int = 10) -> list[dict]:
    if not DISPATCH_ROOT.exists():
        return []
    dirs = [p for p in DISPATCH_ROOT.iterdir() if p.is_dir()]
    dirs.sort(key=lambda p: p.name, reverse=True)
    out = []
    for d in dirs[:n]:
        try:
            meta = json.loads((d / "meta.json").read_text())
            result_file = d / "result.json"
            result = json.loads(result_file.read_text()) if result_file.exists() else None
            if result is None and meta.get("status") == "running":
                meta["status"] = _derived_status(meta, None, _pid_alive(meta.get("monitor_pid")))
            out.append({
                "dispatch_id": d.name,
                "task_kind": meta.get("task_kind"),
                "backend": meta.get("backend"),
                "model": meta.get("model"),
                "project": Path(meta.get("project_path", "?")).name,
                "status": meta.get("status"),
                "started_at": meta.get("started_at"),
                "exit_code": result.get("exit_code") if result else None,
                "cost_usd": result.get("estimated_cost_usd") if result else None,
            })
        except Exception:
            continue
    return out


def _pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def kill(dispatch_id: str) -> bool:
    """Best-effort terminate a running dispatch's monitor (and its children)."""
    d = _dispatch_dir(dispatch_id)
    if not d.exists():
        raise FileNotFoundError(f"no dispatch: {dispatch_id}")
    meta = json.loads((d / "meta.json").read_text())
    mpid = meta.get("monitor_pid")
    if not mpid:
        return False
    try:
        os.killpg(os.getpgid(mpid), signal.SIGTERM)
        return True
    except (ProcessLookupError, PermissionError):
        return False


# ───────────────────────────────────────────────────────────────────
# butler-core path (switch `dispatch` in the active core ConfigVersion)
# ───────────────────────────────────────────────────────────────────
class CoreRefused(RuntimeError):
    """butler-core denied, failed or could not record the dispatch; nothing was started."""


def _core():
    """The deployed core client, or None when the core was never installed."""
    try:
        from lib import butler_core_client
    except ImportError:
        return None
    return butler_core_client


def core_switched() -> bool:
    core = _core()
    return bool(core and core.switched("dispatch"))


def core_start(task_kind: str, project_path: str, prompt: str, *, backend_override: Optional[str] = None,
               model_override: Optional[str] = None, timeout: Optional[int] = None) -> str:
    """Record the dispatch as a butler-core operation; the core starts and follows the worker.

    Validation happens here first so errors read exactly as on the legacy path.
    The core waits up to 30 s for a restarting daemon, then refuses (DEC-061)."""
    if task_kind not in ROUTES:
        raise ValueError(f"unknown task_kind: {task_kind}. Valid: {sorted(ROUTES.keys())}")
    cwd = _resolve_project_path(project_path)
    route = ROUTES[task_kind]
    backend = backend_override or route["backend"]
    if backend not in ("codex", "claude"):
        raise ValueError(f"unknown backend: {backend}")
    _check_confined(task_kind, backend)
    try:
        chain_depth = max(0, int(os.environ.get("BUTLER_CHAIN_DEPTH", "0")))
    except ValueError:
        chain_depth = 0
    dispatch_id = new_dispatch_id()
    params = {"dispatch_id": dispatch_id, "task_kind": task_kind, "project": str(cwd), "prompt": prompt,
              "backend": backend, "model": model_override or route["model"],
              "timeout": timeout or route.get("timeout", DEFAULT_TIMEOUT), "chain_depth": chain_depth}
    core = _core()
    client = core.Client()
    try:
        op = client.execute(f"dispatch.{backend}", "butler", f"project:{cwd}", params, f"dispatch:{dispatch_id}",
                            principal="agent:butler", timeout=90)
    except core.CoreUnavailable:
        raise CoreRefused("butler-core is unavailable; the dispatch was not started. Retry in a minute.") from None
    except core.CoreError as error:
        raise CoreRefused(f"butler-core refused the dispatch: {error.message or error.code}") from None
    state = op.get("state")
    if state == "running":
        return dispatch_id
    if state in ("requested", "dispatching"):
        sys.stderr.write(f"butler-core accepted the dispatch ({op.get('id')}); the worker is starting.\n")
        return dispatch_id
    reason = op.get("reason") or state
    raise CoreRefused(f"butler-core did not start the dispatch ({state}): {reason}")


def core_cancel(dispatch_id: str) -> Optional[dict]:
    """Stop a core-tracked dispatch through the core; None when the core does not know it."""
    core = _core()
    client = core.Client()
    try:
        op = client.call_waiting("operation.get", idempotency_key=f"dispatch:{dispatch_id}")
    except core.CoreError as error:
        if error.code == "not_found":
            return None
        raise CoreRefused(f"butler-core refused: {error.message or error.code}") from None
    except core.CoreUnavailable:
        raise CoreRefused("butler-core is unavailable; nothing was stopped. Retry in a minute.") from None
    return client.call("cancel", operation=op["id"])


def final_output(dispatch_id: str) -> str:
    """The worker's final answer: the claude `result` text, else the whole output log."""
    d = _dispatch_dir(dispatch_id)
    meta = json.loads((d / "meta.json").read_text())
    text = (d / "output.log").read_text() if (d / "output.log").exists() else ""
    if meta.get("backend") == "claude":
        for line in reversed(text.splitlines()):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "result" and isinstance(event.get("result"), str):
                return event["result"]
    return text


# ───────────────────────────────────────────────────────────────────
# CLI
# ───────────────────────────────────────────────────────────────────
def _print_routes_help():
    print("\n  Sync (block until done):", file=sys.stderr)
    print("    butler-dispatch <task_kind> --project <path> --prompt 'text' [opts]", file=sys.stderr)
    print("\n  Async (returns dispatch_id, monitor in background):", file=sys.stderr)
    print("    butler-dispatch start <task_kind> --project <path> --prompt 'text' [opts]", file=sys.stderr)
    print("    butler-dispatch status <dispatch_id>", file=sys.stderr)
    print("    butler-dispatch tail   <dispatch_id> [n_lines]   (default 20)", file=sys.stderr)
    print("    butler-dispatch wait   <dispatch_id> [timeout_sec]   (default 600)", file=sys.stderr)
    print("    butler-dispatch list   [n]   (default 10)", file=sys.stderr)
    print("    butler-dispatch kill   <dispatch_id>", file=sys.stderr)
    print("    butler-dispatch replay-wakes [--json]   (retry dropped wakes once if < 24 h old; report the rest)", file=sys.stderr)
    print("\n  Task kinds:    " + ", ".join(ROUTES.keys()), file=sys.stderr)
    print("  Options:       --backend claude|codex  --model <name>  --timeout <sec>  --json", file=sys.stderr)
    print("\n  Routes:", file=sys.stderr)
    for k, v in ROUTES.items():
        print(f"    {k:14}  → {v['backend']}/{v['model']}", file=sys.stderr)


def _parse_kwargs(args: list[str]) -> dict:
    out = {"project": None, "prompt": None, "backend": None, "model": None,
           "timeout": None, "as_json": False, "id": None}
    rest = list(args)
    while rest:
        a = rest.pop(0)
        if   a == "--project":  out["project"] = rest.pop(0)
        elif a == "--prompt":   out["prompt"]  = rest.pop(0)
        elif a == "--backend":  out["backend"] = rest.pop(0)
        elif a == "--model":    out["model"]   = rest.pop(0)
        elif a == "--timeout":  out["timeout"] = int(rest.pop(0))
        elif a == "--json":     out["as_json"] = True
        elif a == "--id":       out["id"]      = rest.pop(0)  # internal: set by butler-core
        else:
            raise ValueError(f"unknown flag: {a}")
    return out


def _main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__, file=sys.stderr)
        _print_routes_help()
        return 2

    sub = argv[0]

    # Internal: monitor subcommand (not user-facing)
    if sub == "_monitor":
        return _monitor(argv[1])

    # ASYNC subcommands
    if sub == "start":
        if len(argv) < 2:
            sys.stderr.write("usage: start <task_kind> --project P --prompt 'text' [opts]\n"); return 2
        task_kind = argv[1]
        try:
            kw = _parse_kwargs(argv[2:])
        except ValueError as e:
            sys.stderr.write(f"{e}\n"); return 2
        if not kw["project"] or not kw["prompt"]:
            sys.stderr.write("--project and --prompt are required\n"); return 2
        try:
            if kw["id"] is None and core_switched():
                did = core_start(task_kind, kw["project"], kw["prompt"],
                                 backend_override=kw["backend"], model_override=kw["model"],
                                 timeout=kw["timeout"])
            else:
                did = start_dispatch(task_kind, kw["project"], kw["prompt"],
                                     backend_override=kw["backend"], model_override=kw["model"],
                                     timeout=kw["timeout"], dispatch_id=kw["id"])
        except CoreRefused as e:
            sys.stderr.write(f"ERROR: {e}\n"); return 3
        except (ValueError, RuntimeError) as e:
            sys.stderr.write(f"ERROR: {e}\n"); return 1
        print(did)  # stdout: just the id
        sys.stderr.write(f"started {kw['backend'] or ROUTES[task_kind]['backend']}/"
                         f"{kw['model'] or ROUTES[task_kind]['model']} "
                         f"in {Path(kw['project']).name}. "
                         f"Poll: butler-dispatch status {did}\n")
        return 0

    if sub == "status":
        if len(argv) < 2: sys.stderr.write("usage: status <id>\n"); return 2
        try:
            s = status(argv[1])
        except FileNotFoundError as e:
            sys.stderr.write(f"{e}\n"); return 1
        if "--json" in argv:
            print(json.dumps(s, indent=2))
        else:
            print(f"dispatch {s['dispatch_id']}")
            print(f"  task:       {s['task_kind']} → {s['backend']}/{s['model']}")
            print(f"  project:    {Path(s['project_path']).name}")
            print(f"  status:     {s['status']}  (alive={s['alive']}, {s['elapsed_sec']}s elapsed)")
            print(f"  output:     {s['output_lines']} lines  (stderr: {s['stderr_lines']})")
            if s["result"]:
                r = s["result"]
                print(f"  exit:       {r['exit_code']}")
                cost_val = r.get("estimated_cost_usd")
                cost_disp = (
                    f"${cost_val:.4f}"
                    if isinstance(cost_val, (int, float)) and not isinstance(cost_val, bool)
                    else (r.get("cost_status") or "unavailable")
                )
                print(f"  cost est.:  {cost_disp}")
                if r.get("input_tokens") is None and r.get("output_tokens") is None:
                    tok_disp = f"{r['total_tokens']:,} total" if r.get("total_tokens") is not None else "missing"
                    print(f"  tokens:     {tok_disp}")
                else:
                    print(f"  tokens:     {r.get('input_tokens',0)} in / {r.get('output_tokens',0)} out")
        return 0 if s["status"] != "failed" else 1

    if sub == "tail":
        if len(argv) < 2: sys.stderr.write("usage: tail <id> [n]\n"); return 2
        n = int(argv[2]) if len(argv) > 2 and argv[2].isdigit() else 20
        stream = "stderr" if "--stderr" in argv else "output"
        sys.stdout.write(tail(argv[1], n, stream=stream))
        sys.stdout.write("\n")
        return 0

    if sub == "wait":
        if len(argv) < 2: sys.stderr.write("usage: wait <id> [timeout_sec]\n"); return 2
        t = int(argv[2]) if len(argv) > 2 and argv[2].isdigit() else 600
        s = wait(argv[1], timeout=t)
        if "--json" in argv:
            print(json.dumps(s, indent=2))
        else:
            print(f"status: {s['status']}  (elapsed {s['elapsed_sec']}s)")
            if s["result"]:
                cost_val = s["result"].get("estimated_cost_usd")
                cost_disp = (
                    f"${cost_val:.4f}"
                    if isinstance(cost_val, (int, float)) and not isinstance(cost_val, bool)
                    else (s["result"].get("cost_status") or "unavailable")
                )
                print(f"  exit={s['result']['exit_code']}  cost={cost_disp}")
            if s.get("wait_timeout"):
                print(f"  [wait timed out after {t}s — process still running; poll again]")
        return 0 if s["status"] != "failed" else 1

    if sub == "list":
        n = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 10
        items = list_recent(n)
        if "--json" in argv:
            print(json.dumps(items, indent=2))
        else:
            if not items:
                print("(no dispatches)")
                return 0
            print(f"{'id':24}  {'task':14}  {'backend/model':22}  {'project':20}  {'status':8}  cost")
            for i in items:
                bm = f"{i['backend']}/{i['model']}"
                cost = f"${i['cost_usd']:.4f}" if i['cost_usd'] is not None else "-"
                print(f"  {i['dispatch_id']:22}  {i['task_kind']:14}  {bm:22}  {i['project']:20}  {i['status']:8}  {cost}")
        return 0

    if sub == "kill":
        if len(argv) < 2: sys.stderr.write("usage: kill <id>\n"); return 2
        try:
            stopped = core_cancel(argv[1]) if core_switched() else None
            if stopped is not None:
                print(f"stopped: {stopped.get('state')} ({stopped.get('mode')})")
                return 0
            ok = kill(argv[1])
        except CoreRefused as e:
            sys.stderr.write(f"ERROR: {e}\n"); return 3
        except FileNotFoundError as e:
            sys.stderr.write(f"{e}\n"); return 1
        print(f"killed: {ok}")
        return 0

    if sub == "replay-wakes":
        summary = replay_pending_wakes()
        if "--json" in argv:
            print(json.dumps(summary, indent=2))
        else:
            r = summary["reported"]
            print(f"replayed {summary['replayed']}; not replayed: {r['stale']} older than 24 h, {r['unknown']} delivery "
                  f"unknown, {r['failed_again']} failed again, {r['no_record']} no dispatch record"
                  + ("; another replay is running" if summary["busy"] else ""))
        return 0

    # SYNC default — sub is a task_kind
    if sub in ROUTES:
        try:
            kw = _parse_kwargs(argv[1:])
        except ValueError as e:
            sys.stderr.write(f"{e}\n"); return 2
        if not kw["project"] or not kw["prompt"]:
            sys.stderr.write("--project and --prompt are required\n"); return 2
        if core_switched():
            try:
                did = core_start(sub, kw["project"], kw["prompt"], backend_override=kw["backend"],
                                 model_override=kw["model"], timeout=kw["timeout"])
            except CoreRefused as e:
                sys.stderr.write(f"ERROR: {e}\n"); return 3
            except (ValueError, RuntimeError) as e:
                sys.stderr.write(f"ERROR: {e}\n"); return 1
            limit = (kw["timeout"] or ROUTES[sub].get("timeout", DEFAULT_TIMEOUT)) + 120
            deadline = time.time() + 60
            while not (_dispatch_dir(did) / "meta.json").exists() and time.time() < deadline:
                time.sleep(1)
            if not (_dispatch_dir(did) / "meta.json").exists():
                sys.stderr.write(f"ERROR: butler-core has not started dispatch {did} within 60 s; "
                                 f"check `butler-dispatch status {did}` later\n")
                return 3
            s = wait(did, timeout=limit)
            if kw["as_json"]:
                print(json.dumps(s, indent=2))
            else:
                sys.stdout.write(final_output(did))
                sys.stderr.write(f"\n--- dispatched via butler-core: {sub} → {s['backend']}/{s['model']} "
                                 f"({s['elapsed_sec']}s, status={s['status']}, id={did}) ---\n")
            return 0 if s["status"] == "done" else 1
        try:
            r = dispatch(sub, kw["project"], kw["prompt"],
                         backend_override=kw["backend"], model_override=kw["model"],
                         timeout=kw["timeout"])
        except (ValueError, RuntimeError) as e:
            sys.stderr.write(f"ERROR: {e}\n"); return 1
        if kw["as_json"]:
            print(json.dumps(dataclasses.asdict(r), indent=2))
        else:
            sys.stdout.write(r.stdout)
            if r.stderr:
                sys.stderr.write(f"\n--- stderr ---\n{r.stderr}\n")
            cost_disp = (
                f"~${r.estimated_cost_usd:.4f}"
                if isinstance(r.estimated_cost_usd, (int, float)) and not isinstance(r.estimated_cost_usd, bool)
                else f"cost={r.cost_status}"
            )
            sys.stderr.write(f"\n--- dispatched: {r.task_kind} → {r.backend}/{r.model} "
                             f"({r.duration_sec:.1f}s, {cost_disp}, exit={r.exit_code}) ---\n")
        return 0 if r.success else r.exit_code

    sys.stderr.write(f"unknown subcommand: {sub}\n")
    _print_routes_help()
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
