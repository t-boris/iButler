"""Health / self-diagnosis — what the butler should check on every session start.

Public API:
    check() -> HealthReport
    write_state_file() -> None       # writes state/HEALTH.json (machine-readable for the agent)

Produces a list of findings, each with severity (FAIL / WARN / OK), what failed,
and a proposed fix command (shell or config change).

The intent: when the agent crashes, the NEXT session reads HEALTH.json and surfaces
the root cause instead of replying generically.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

try:
    import yaml
except ImportError:
    yaml = None

WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
CONFIG_FILE = Path.home() / ".openclaw" / "openclaw.json"
SUBAGENTS_RUNS = Path.home() / ".openclaw" / "subagents" / "runs.json"
STATE_FILE = WORKSPACE / "state" / "HEALTH.json"


def _parse_telegram_id(value: object) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if text.startswith("telegram:"):
        text = text[len("telegram:"):].strip()
    return int(text) if re.fullmatch(r"-?[0-9]{5,20}", text) else None


def _resolve_owner_telegram_id(cfg: Optional[dict] = None) -> Optional[int]:
    """Resolve expected owner numeric Telegram ID from env, runtime.json, safety.yaml, or openclaw.json."""
    override = _parse_telegram_id(os.environ.get("BUTLER_OWNER_TELEGRAM_ID"))
    if override is not None:
        return override
    cfg_env = os.environ.get("BUTLER_RUNTIME_CONFIG", "").strip()
    runtime_path = Path(cfg_env).expanduser() if cfg_env else (Path.home() / ".local/share/butler-core/runtime.json")
    try:
        if not runtime_path.is_symlink() and runtime_path.is_file() and runtime_path.stat().st_size <= 65536:
            data = json.loads(runtime_path.read_text(encoding="utf-8"))
            schema = data.get("schema") if isinstance(data, dict) else False
            if isinstance(data, dict) and (schema is None or (type(schema) is int and schema == 1)):
                found = _parse_telegram_id(data.get("owner_telegram_id"))
                if found is not None:
                    return found
    except (OSError, ValueError):
        pass
    safety_path = WORKSPACE / "policies" / "safety.yaml"
    if yaml is not None and safety_path.is_file():
        try:
            safety = yaml.safe_load(safety_path.read_text(encoding="utf-8"))
            allow = (safety or {}).get("owner_allowlist", {}).get("telegram")
            if isinstance(allow, list):
                ids = [parsed for item in allow if (parsed := _parse_telegram_id(item)) is not None]
                if len(ids) == 1:
                    return ids[0]
        except Exception:
            pass
    if cfg is None and CONFIG_FILE.is_file():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = None
    if isinstance(cfg, dict):
        allow = (cfg.get("channels", {}).get("telegram", {})
                    .get("accounts", {}).get("butler", {}).get("allowFrom"))
        if isinstance(allow, list):
            ids = [parsed for item in allow if (parsed := _parse_telegram_id(item)) is not None]
            if len(ids) == 1:
                return ids[0]
    return None


@dataclass
class Finding:
    severity: str   # "FAIL" | "WARN" | "OK"
    area: str       # "config" | "subagent" | "vault" | "python" | "claude-cli" | "policy" | "files"
    title: str
    detail: str
    fix: Optional[str] = None  # shell command or human-readable instruction


@dataclass
class HealthReport:
    generated_at: str
    findings: list[Finding]

    @property
    def any_fail(self) -> bool:
        return any(f.severity == "FAIL" for f in self.findings)

    @property
    def any_warn(self) -> bool:
        return any(f.severity == "WARN" for f in self.findings)

    @property
    def summary(self) -> str:
        f = sum(1 for x in self.findings if x.severity == "FAIL")
        w = sum(1 for x in self.findings if x.severity == "WARN")
        return f"{f} FAIL, {w} WARN, {len(self.findings)-f-w} OK"


def _check_python_deps() -> list[Finding]:
    out = []
    if yaml is None:
        out.append(Finding("FAIL", "python", "pyyaml missing",
                           "Cannot parse policies/manifests",
                           "pip3 install pyyaml"))
    else:
        out.append(Finding("OK", "python", "pyyaml available", "", None))
    return out


def _check_files() -> list[Finding]:
    # Post-simplification (2026-05-26): single CLAUDE.md + LESSONS.md + lib/ + policies/.
    # Per-project manifests / skill SKILL.md files were archived as over-engineered.
    required = [
        "CLAUDE.md", "LESSONS.md",
        "policies/write.yaml", "policies/cost.yaml", "policies/safety.yaml",
        "lib/vault.py", "lib/tasks.py", "lib/daily.py", "lib/memory.py",
        "lib/cost.py", "lib/interests.py", "lib/bootstrap.py", "lib/health.py",
    ]
    out = []
    for rel in required:
        p = WORKSPACE / rel
        if not p.exists():
            out.append(Finding("FAIL", "files", f"missing: {rel}",
                               "Required workspace file not present",
                               f"restore from {WORKSPACE}/state/archive-2026-05-26-simplification/"))
    return out or [Finding("OK", "files", "all required workspace files present", "")]


def _check_config_models() -> list[Finding]:
    """Verify required models registered in agents.defaults.models."""
    out = []
    if not CONFIG_FILE.exists():
        return [Finding("FAIL", "config", "openclaw.json missing", str(CONFIG_FILE),
                        "openclaw doctor")]
    cfg = json.loads(CONFIG_FILE.read_text())
    models = set(cfg.get("agents", {}).get("defaults", {}).get("models", {}).keys())
    # Required models for butler operation (anthropic/* and claude-cli/* of the same model
    # for subagent transcript-compaction lookups).
    required_pairs = [
        ("anthropic/claude-sonnet-4-6", "claude-cli/claude-sonnet-4-6"),
        ("anthropic/claude-opus-4-7", "claude-cli/claude-opus-4-7"),
        ("anthropic/claude-haiku-4-5", "claude-cli/claude-haiku-4-5"),
    ]
    for primary, runtime_form in required_pairs:
        if runtime_form not in models:
            out.append(Finding(
                "FAIL", "config",
                f"model not registered: {runtime_form}",
                f"Subagent compaction will fail with 'Unknown model: {runtime_form}'. "
                f"Lesson L-2026-05-26-1.",
                f"openclaw config set 'agents.defaults.models.{runtime_form}' '{{}}'",
            ))
    if not out:
        out.append(Finding("OK", "config", "required claude-cli/* models registered", ""))
    return out


def _check_butler_in_agents() -> list[Finding]:
    if not CONFIG_FILE.exists():
        return []
    cfg = json.loads(CONFIG_FILE.read_text())
    agents = [a.get("id") for a in cfg.get("agents", {}).get("list", [])]
    if "butler" not in agents:
        return [Finding(
            "FAIL", "config", "butler not in agents.list",
            f"agents currently: {agents}. The patch may not have applied.",
            "openclaw config patch --file ~/Projects/MacStudioButler/openclaw.patch-butler.json5",
        )]
    return [Finding("OK", "config", f"butler registered in agents.list", f"agents: {agents}")]


def _check_butler_telegram_enabled() -> list[Finding]:
    if not CONFIG_FILE.exists():
        return []
    cfg = json.loads(CONFIG_FILE.read_text())
    butler_acct = (cfg.get("channels", {}).get("telegram", {})
                      .get("accounts", {}).get("butler", {}))
    if not butler_acct:
        return [Finding("FAIL", "config", "butler telegram account missing", "",
                        "openclaw config patch --file ~/Projects/MacStudioButler/openclaw.patch-butler.json5")]
    if not butler_acct.get("enabled"):
        return [Finding("WARN", "config", "butler telegram account disabled",
                        "Bot won't receive messages.",
                        "openclaw config set channels.telegram.accounts.butler.enabled true")]
    return [Finding("OK", "config", "butler telegram enabled", "")]


def _check_recent_subagent_errors(within_minutes: int = 60) -> list[Finding]:
    """Surface any FAILED subagent runs from butler within the recent window.

    Downgrades to WARN if the suggested fix appears to have been applied
    (e.g. the previously-missing model is now in config).
    """
    out = []
    if not SUBAGENTS_RUNS.exists():
        return out
    try:
        d = json.loads(SUBAGENTS_RUNS.read_text())
    except json.JSONDecodeError:
        return [Finding("WARN", "subagent", "subagents/runs.json unparseable",
                        "Could not check for recent subagent errors", None)]

    # Load current models registry for staleness check
    current_models: set[str] = set()
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text())
            current_models = set(cfg.get("agents", {}).get("defaults", {}).get("models", {}).keys())
        except Exception:
            pass

    now_ms = dt.datetime.now(dt.timezone.utc).timestamp() * 1000
    cutoff_ms = now_ms - within_minutes * 60 * 1000
    for rid, r in d.get("runs", {}).items():
        if "butler" not in json.dumps(r):
            continue
        outcome = r.get("outcome", {})
        if outcome.get("status") != "error":
            continue
        ended = outcome.get("endedAt", 0)
        if ended < cutoff_ms:
            continue
        err = outcome.get("error", "")
        fix = None
        stale = False  # error refers to a problem that's been fixed since
        if "Unknown model:" in err:
            m = re.search(r"Unknown model: ([^\s]+)", err)
            if m:
                missing_model = m.group(1)
                fix = f"openclaw config set 'agents.defaults.models.{missing_model}' '{{}}'"
                if missing_model in current_models:
                    stale = True
        elif "Credit balance" in err or "credit" in err.lower():
            fix = "Top up Anthropic API balance, OR ensure claude-cli is using subscription auth (not ANTHROPIC_API_KEY)"

        if stale:
            out.append(Finding(
                "WARN", "subagent",
                f"stale butler subagent failure: {rid[:8]} (fix appears applied)",
                f"Previously failed: {err[:200]}",
                "no action needed — verifying the fix took effect can be done by triggering a fresh subagent run",
            ))
        else:
            out.append(Finding(
                "FAIL", "subagent",
                f"recent butler subagent failure: {rid[:8]}",
                err[:400],
                fix,
            ))
    return out


def _check_claude_cli() -> list[Finding]:
    cli = Path.home() / ".local" / "bin" / "claude"
    if not cli.exists():
        return [Finding("FAIL", "claude-cli", f"claude CLI not found at {cli}",
                        "Check installation.", "which claude")]
    return [Finding("OK", "claude-cli", "claude CLI present", str(cli))]


def _check_acp_safe() -> list[Finding]:
    """ACP multi-agent fix: each non-built-in agent needs runtime.acp.agent
    mapping to a built-in harness (claude, codex, etc.) — see openclaw
    issue #48136 and L-2026-05-26-10. Without it, dispatch fails with
    'MissingAgentHarnessError: Requested agent harness "<agent-id>" is not registered'.
    """
    if not CONFIG_FILE.exists():
        return []
    cfg = json.loads(CONFIG_FILE.read_text())
    acp_enabled = cfg.get("acp", {}).get("enabled", False)
    agents = cfg.get("agents", {}).get("list", [])
    if not acp_enabled:
        return [Finding("OK", "acp", f"acp disabled (agents={len(agents)})", "")]

    BUILT_IN_HARNESSES = {"claude", "codex", "copilot", "cursor", "droid",
                          "gemini", "opencode", "openclaw", "pi", "iflow",
                          "kilocode", "kimi", "kiro", "qwen"}
    out = []
    for a in agents:
        aid = a.get("id", "?")
        if aid in BUILT_IN_HARNESSES:
            continue  # matches harness name natively, no mapping needed
        runtime = a.get("runtime", {}) or {}
        if runtime.get("type") != "acp":
            out.append(Finding(
                "FAIL", "acp",
                f"agent '{aid}' lacks runtime.type=acp",
                "Will fail with 'harness not registered' on dispatch (openclaw#48136)",
                f"add to agents.list[id={aid}]: runtime: {{type:'acp', acp:{{agent:'claude', backend:'acpx', cwd:'<workspace>'}}}}",
            ))
            continue
        acp_agent = runtime.get("acp", {}).get("agent")
        if acp_agent not in BUILT_IN_HARNESSES:
            out.append(Finding(
                "FAIL", "acp",
                f"agent '{aid}' has runtime.acp.agent='{acp_agent}' (not a built-in harness)",
                f"Must be one of: {sorted(BUILT_IN_HARNESSES)}",
                f"set agents.list[id={aid}].runtime.acp.agent = 'claude'",
            ))
            continue
    if not out:
        return [Finding("OK", "acp",
                        f"acp on, {len(agents)} agents all mapped to built-in harnesses",
                        "")]
    return out


def _check_access_locked() -> list[Finding]:
    """Single-user invariant: only the configured owner TG id can talk to butler.
    Any drift → FAIL (assume compromise until confirmed)."""
    if not CONFIG_FILE.exists():
        return []
    cfg = json.loads(CONFIG_FILE.read_text())
    butler = cfg.get("channels", {}).get("telegram", {}).get("accounts", {}).get("butler", {})
    out = []
    if butler.get("dmPolicy") != "allowlist":
        out.append(Finding(
            "FAIL", "access",
            f"dmPolicy != allowlist (currently {butler.get('dmPolicy')!r})",
            "Anyone could DM the butler — single-user invariant violated",
            "openclaw config set channels.telegram.accounts.butler.dmPolicy '\"allowlist\"'",
        ))
    allowFrom = butler.get("allowFrom", [])
    expected_owner = _resolve_owner_telegram_id(cfg)
    if expected_owner is None:
        out.append(Finding(
            "FAIL", "access",
            f"owner Telegram id not configured (allowFrom={allowFrom})",
            "Set BUTLER_OWNER_TELEGRAM_ID, publish runtime.json, or configure a single-owner allowFrom.",
            "openclaw config set 'channels.telegram.accounts.butler.allowFrom' '[<OWNER_TELEGRAM_ID>]'",
        ))
    elif allowFrom != [expected_owner] and allowFrom != [str(expected_owner)]:
        out.append(Finding(
            "FAIL", "access",
            f"allowFrom drifted: {allowFrom} (expected [{expected_owner}])",
            "An unexpected TG id has access. Assume compromise until Boris confirms intentional add.",
            f"openclaw config set 'channels.telegram.accounts.butler.allowFrom' '[{expected_owner}]'",
        ))
    if butler.get("groupPolicy") not in ("disabled", None):
        out.append(Finding(
            "FAIL", "access",
            f"groupPolicy != disabled (currently {butler.get('groupPolicy')!r})",
            "Group access enabled — single-user invariant violated",
            "openclaw config set channels.telegram.accounts.butler.groupPolicy '\"disabled\"'",
        ))
    return out or [Finding("OK", "access", "single-user lock intact (Boris only)", "")]


def _check_codex_cli() -> list[Finding]:
    cli = Path("/opt/homebrew/bin/codex")
    if not cli.exists():
        return [Finding(
            "WARN", "codex-cli",
            "codex CLI not found — dispatch routes for architecture/research/docs will fall back to claude opus",
            "", "brew install codex",
        )]
    return [Finding("OK", "codex-cli", "codex CLI present", str(cli))]


def _check_audio_transcription() -> list[Finding]:
    """Verify audio.transcription.command is configured + script exists + key present."""
    if not CONFIG_FILE.exists():
        return []
    cfg = json.loads(CONFIG_FILE.read_text())
    tx = cfg.get("audio", {}).get("transcription", {})
    cmd = tx.get("command", [])
    if not cmd:
        return [Finding(
            "FAIL", "audio",
            "audio.transcription.command not configured",
            "Voice messages will fail. Bot replies generic error on audio input.",
            "openclaw config patch --file ~/Projects/MacStudioButler/openclaw.patch-butler-audio.json5",
        )]
    script = cmd[0]
    if not Path(script).exists():
        return [Finding(
            "FAIL", "audio",
            f"transcription script missing: {script}",
            "audio.transcription.command points to a non-existent file.",
            f"Restore: cp /backup/transcribe-via-openai {script} && chmod +x {script}",
        )]
    if not (Path(script).stat().st_mode & 0o111):
        return [Finding(
            "FAIL", "audio",
            f"transcription script not executable: {script}",
            "openclaw will fail to spawn it",
            f"chmod +x {script}",
        )]
    # Whisper API key present?
    key = cfg.get("skills", {}).get("entries", {}).get("openai-whisper-api", {}).get("apiKey")
    if not key:
        return [Finding(
            "WARN", "audio",
            "OpenAI whisper API key missing",
            "transcription script will fail at runtime",
            "Set skills.entries.openai-whisper-api.apiKey in openclaw.json",
        )]
    return [Finding("OK", "audio", "transcription configured (OpenAI whisper)", "")]


def _check_openclaw_tools_patch() -> list[Finding]:
    """Verify that openclaw's claude-cli backend has been patched to include Bash/Read."""
    import glob
    candidates = glob.glob("/opt/homebrew/lib/node_modules/openclaw/dist/cli-backend-*.js")
    if not candidates:
        return [Finding("WARN", "patch", "openclaw cli-backend not found",
                        "Cannot verify Bash/Read tool access patch",
                        "Check openclaw installation")]
    cli = candidates[0]
    try:
        text = Path(cli).read_text()
    except Exception as e:
        return [Finding("WARN", "patch", "openclaw cli-backend unreadable",
                        str(e), None)]
    if "Bash,Read,Grep" in text:
        return [Finding("OK", "patch", "openclaw tools patch present",
                        "Bash/Read/Grep/Edit/Write granted to claude-cli", None)]
    return [Finding(
        "FAIL", "patch",
        "openclaw cli-backend NOT patched — agent has no Bash/Read access",
        "Without the patch, the agent can't run butler-selfcheck or read project files. "
        "Self-healing won't work. See LESSONS.md L-2026-05-26-3.",
        "~/.openclaw/workspace-butler/bin/patch-openclaw-tools && "
        "pkill -9 -f 'dist/index.*gateway'  # launchd respawns",
    )]


def _check_vault() -> list[Finding]:
    if yaml is None:
        return []
    pol = yaml.safe_load((WORKSPACE / "policies/write.yaml").read_text())
    vault_path = Path(pol["vault"]["path"]).expanduser()
    if not vault_path.exists():
        return [Finding("FAIL", "vault", f"vault path missing: {vault_path}",
                        "Configured in policies/write.yaml", None)]
    out = [Finding("OK", "vault", f"vault reachable at {vault_path}", "")]
    for sub in ("Tasks", "Knowledge", "Goals", "Daily Notes"):
        if not (vault_path / sub).exists():
            out.append(Finding("WARN", "vault", f"missing folder: {sub}",
                               "Some skills expect this folder.", f"mkdir -p '{vault_path/sub}'"))
    return out


def check() -> HealthReport:
    findings: list[Finding] = []
    findings += _check_python_deps()
    findings += _check_files()
    findings += _check_config_models()
    findings += _check_butler_in_agents()
    findings += _check_butler_telegram_enabled()
    findings += _check_acp_safe()
    findings += _check_access_locked()
    findings += _check_claude_cli()
    findings += _check_codex_cli()
    findings += _check_vault()
    findings += _check_openclaw_tools_patch()
    findings += _check_audio_transcription()
    findings += _check_recent_subagent_errors(within_minutes=30)
    return HealthReport(
        generated_at=dt.datetime.now(dt.timezone.utc).isoformat() + "Z",
        findings=findings,
    )


def write_state_file() -> str:
    report = check()
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps({
        "generated_at": report.generated_at,
        "summary": report.summary,
        "any_fail": report.any_fail,
        "any_warn": report.any_warn,
        "findings": [asdict(f) for f in report.findings],
    }, indent=2))
    return str(STATE_FILE)


def _main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "check"
    report = check()
    if cmd == "check":
        # Pretty print
        for f in report.findings:
            icon = {"FAIL": "❌", "WARN": "⚠️ ", "OK": "✅"}.get(f.severity, "?")
            print(f"  {icon} [{f.area:10}] {f.title}")
            if f.detail and f.severity != "OK":
                print(f"           detail: {f.detail}")
            if f.fix:
                print(f"           fix:    {f.fix}")
        print(f"\nSummary: {report.summary}")
        # Always also write the state file for the agent to read
        write_state_file()
        return 1 if report.any_fail else 0
    elif cmd == "write":
        path = write_state_file()
        print(path)
        return 0
    elif cmd == "json":
        print(json.dumps({
            "generated_at": report.generated_at,
            "summary": report.summary,
            "any_fail": report.any_fail,
            "any_warn": report.any_warn,
            "findings": [asdict(f) for f in report.findings],
        }, indent=2))
        return 0
    else:
        sys.stderr.write(f"unknown command: {cmd}\n")
        return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
