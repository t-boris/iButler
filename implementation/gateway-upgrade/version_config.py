#!/usr/bin/env python3
"""Version-control ~/.openclaw configuration while keeping every secret outside Git.

Maintains:
- strict .gitignore excluding openclaw.json, .env, exec-approvals.json, credentials, runtime state
- executable .git/hooks/pre-commit blocking forbidden files and inline secret patterns
- sanitized openclaw.sanitized.json mirror with inline secret literals redacted
- zero-leak verification scanning every tracked file against all collected secrets
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any


REDACTED = "<REDACTED>"

ENV_PLACEHOLDER_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")

NON_SECRET_KEYS = {
    "mode",
    "provider",
    "kind",
    "type",
    "header",
    "authheader",
    "tokensource",
    "tokenstatus",
    "contexttokens",
    "maxtokens",
    "reservetokens",
    "keeprecenttokens",
    "reservetokensfloor",
    "softthresholdtokens",
    "sessionkey",
    "defaultsessionkey",
    "allowedsessionkeyprefixes",
    "allowrequestsessionkey",
    "tokenfile",
}

SECRET_KEY_SUFFIXES = (
    "token",
    "apikey",
    "secret",
    "password",
    "passwd",
    "cookie",
    "privatekey",
    "accesskey",
    "signingkey",
)

SECRET_CONTENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk-prefix", re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{6,}")),
    ("pplx-prefix", re.compile(r"(?<![A-Za-z0-9_])pplx-[A-Za-z0-9_-]{6,}")),
    ("ghp-prefix", re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{10,}")),
    ("xoxb-prefix", re.compile(r"(?<![A-Za-z0-9_])xoxb-[A-Za-z0-9-]{10,}")),
    ("AIza-prefix", re.compile(r"(?<![A-Za-z0-9_])AIza[A-Za-z0-9_-]{10,}")),
    ("private-key-pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "botToken-literal",
        re.compile(r'"botToken"\s*:\s*"(?!<REDACTED>|\$\{[A-Za-z_][A-Za-z0-9_]*\}")[^"]{6,}"'),
    ),
)

GITIGNORE_ENTRIES: tuple[str, ...] = (
    "# OpenClaw gateway configuration version control (.gitignore)",
    "# Managed by implementation/gateway-upgrade/version_config.py",
    "",
    "# Live secrets and raw configuration",
    "openclaw.json",
    "openclaw.json.*",
    ".env",
    ".env.*",
    "!.env.template",
    "service-env/",
    "exec-approvals.json",
    "credentials/",
    "secrets/",
    "identity/",
    "config-journal-fingerprint.key",
    "client/",
    "",
    "# Runtime state, caches, sessions, and workspaces",
    "control/",
    "state/",
    "session-sqlite-migration-runs/",
    "devices/",
    "nodes/",
    "agents/",
    "backups/",
    "browser/",
    "media/",
    "memory/",
    "plugin-state/",
    "tasks/",
    "flows/",
    "tmp/",
    "logs/",
    "delivery-queue/",
    "extensions/",
    "npm/node_modules/",
    "npm/package-lock.json",
    "tools/",
    "workspace*/",
    "completions/",
    "plugins/",
    "plugin-skills/",
    "subagents/",
    "telegram/",
    "tui/",
    "acpx/",
    "locks/",
    "wrappers/locks/",
    "cron/jobs-state.json",
    "cron/jobs.json.*",
    "cron/*.migrated",
    "cron/runs/",
    "*.sqlite*",
    "*.db*",
    "*.sock",
    "*.bak*",
    ".DS_Store",
    "gateway-instance-id",
    "gateway-supervisor-restart-handoff.json",
    "update-check.json",
    "ai.openclaw.gateway.plist.*",
)

REQUIRED_GITIGNORE_RULES: tuple[str, ...] = tuple(
    line for line in GITIGNORE_ENTRIES if line and not line.startswith("#")
)

TRACKED_CANDIDATES: tuple[str, ...] = (
    ".gitignore",
    "openclaw.sanitized.json",
    ".env.template",
    "ngrok-policy.yml",
    "cron/jobs.json",
    "npm/package.json",
    "wrappers/claude-serialized",
    "wrappers/gateway-preflight-wrapper.sh",
    "hooks/transforms/tetyana-dyck-ci.mjs",
)

FORBIDDEN_TRACKED_EXACT = {
    "openclaw.json",
    ".env",
    "exec-approvals.json",
    "config-journal-fingerprint.key",
}

FORBIDDEN_TRACKED_PREFIXES = (
    "openclaw.json.",
    "service-env/",
    "credentials/",
    "secrets/",
    "identity/",
    "client/",
    "control/",
    "state/",
    "devices/",
    "nodes/",
    "agents/",
    "backups/",
    "ai.openclaw.gateway.plist.",
)

PRE_COMMIT_HOOK = """#!/bin/sh
# Managed by implementation/gateway-upgrade/version_config.py
# Blocks committing raw configs, secret files, or inline credential tokens.
set -eu

staged="$(git diff --cached --name-only --diff-filter=ACMR)"
if [ -z "${staged}" ]; then
  exit 0
fi

fail=0

printf '%s\\n' "${staged}" | while IFS= read -r path; do
  [ -z "${path}" ] && continue
  case "${path}" in
    openclaw.json|openclaw.json.*|.env|exec-approvals.json|config-journal-fingerprint.key|service-env/*|credentials/*|secrets/*|identity/*|client/*|control/*|state/*|devices/*|nodes/*|*.sqlite*|*.db*|*.bak*|ai.openclaw.gateway.plist.*)
      echo "[pre-commit] BLOCKED forbidden secret/runtime path: ${path}" >&2
      exit 1
      ;;
    .env.template)
      ;;
    .env.*)
      echo "[pre-commit] BLOCKED forbidden env file: ${path}" >&2
      exit 1
      ;;
  esac

  content="$(git show ":${path}" 2>/dev/null || true)"
  if printf '%s' "${content}" | grep -Eq '(^|[^A-Za-z0-9_])(sk-[A-Za-z0-9_-]{6,}|pplx-[A-Za-z0-9_-]{6,}|ghp_[A-Za-z0-9]{10,}|xoxb-[A-Za-z0-9-]{10,}|AIza[A-Za-z0-9_-]{10,})'; then
    echo "[pre-commit] BLOCKED secret token prefix detected in: ${path}" >&2
    exit 1
  fi
  if printf '%s' "${content}" | grep -Eq '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'; then
    echo "[pre-commit] BLOCKED private key material detected in: ${path}" >&2
    exit 1
  fi
  if printf '%s' "${content}" | grep -Eq '"botToken"[[:space:]]*:[[:space:]]*"[^"$<]'; then
    echo "[pre-commit] BLOCKED literal botToken detected in: ${path}" >&2
    exit 1
  fi
done
"""


def _normalize_key(key: str) -> str:
    return re.sub(r"[_-]", "", key.lower())


def is_secret_key(key: str) -> bool:
    norm = _normalize_key(key)
    if norm in NON_SECRET_KEYS:
        return False
    return any(norm == suffix or norm.endswith(suffix) for suffix in SECRET_KEY_SUFFIXES)


def is_secret_ref(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and {"source", "provider", "id"}.issubset(value.keys())
        and isinstance(value.get("source"), str)
        and isinstance(value.get("id"), str)
    )


def _walk_sanitize(node: Any, path: str, secrets: list[tuple[str, str]]) -> Any:
    if isinstance(node, dict):
        result: dict[str, Any] = {}
        for key, value in node.items():
            child_path = f"{path}.{key}" if path else str(key)
            if is_secret_key(str(key)):
                if is_secret_ref(value):
                    result[key] = copy.deepcopy(value)
                elif isinstance(value, str):
                    stripped = value.strip()
                    if not stripped or stripped == REDACTED or ENV_PLACEHOLDER_RE.match(stripped):
                        result[key] = value
                    else:
                        if len(stripped) >= 8:
                            secrets.append((child_path, stripped))
                        result[key] = REDACTED
                elif isinstance(value, (dict, list)):
                    result[key] = _walk_sanitize(value, child_path, secrets)
                else:
                    result[key] = value
            else:
                result[key] = _walk_sanitize(value, child_path, secrets)
        return result
    if isinstance(node, list):
        return [_walk_sanitize(item, f"{path}[{idx}]", secrets) for idx, item in enumerate(node)]
    return node


def sanitize_config_with_secrets(data: Any) -> tuple[Any, list[tuple[str, str]]]:
    """Return (sanitized_copy, list_of_(json_path, redacted_secret_value))."""
    secrets: list[tuple[str, str]] = []
    sanitized = _walk_sanitize(data, "", secrets)
    return sanitized, secrets


def sanitize_config(data: Any) -> Any:
    """Return a deep copy of config data with inline literal secrets redacted."""
    sanitized, _ = sanitize_config_with_secrets(data)
    return sanitized


def collect_env_secrets(env_path: Path) -> list[tuple[str, str]]:
    """Parse KEY=VALUE entries from .env and return (label, value) for values len >= 8."""
    if not env_path.is_file():
        return []
    secrets: list[tuple[str, str]] = []
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if len(val) >= 8 and not ENV_PLACEHOLDER_RE.match(val):
            secrets.append((f".env:{key}", val))
    return secrets


def is_forbidden_tracked_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    if norm == ".env.template":
        return False
    if norm in FORBIDDEN_TRACKED_EXACT:
        return True
    if norm.startswith(".env."):
        return True
    if any(norm.startswith(prefix) for prefix in FORBIDDEN_TRACKED_PREFIXES):
        return True
    if ".sqlite" in norm or norm.endswith(".db") or ".db-" in norm or ".bak" in norm:
        return True
    return False


def scan_files_for_leaks(
    root: Path,
    rel_paths: list[str],
    secrets: list[tuple[str, str]],
) -> list[str]:
    """Scan listed relative paths under root for leaked secrets or secret patterns."""
    findings: list[str] = []
    unique_secrets: list[tuple[str, str]] = []
    seen_vals: set[str] = set()
    for label, val in secrets:
        if len(val) >= 8 and val not in seen_vals:
            seen_vals.add(val)
            unique_secrets.append((label, val))

    for rel in sorted(set(rel_paths)):
        if is_forbidden_tracked_path(rel):
            findings.append(f"forbidden path tracked: {rel}")
            continue
        full = root / rel
        if not full.is_file():
            continue
        text = full.read_text(encoding="utf-8", errors="replace")
        for label, secret_val in unique_secrets:
            if secret_val in text:
                findings.append(f"secret substring leak ({label}) in {rel}")
        for pattern_name, pattern in SECRET_CONTENT_PATTERNS:
            if pattern.search(text):
                findings.append(f"secret pattern match ({pattern_name}) in {rel}")
    return findings


def _atomic_write(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _run_git(openclaw_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(openclaw_dir), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _ensure_git_identity(openclaw_dir: Path) -> None:
    name = _run_git(openclaw_dir, "config", "--get", "user.name", check=False)
    if name.returncode != 0 or not name.stdout.strip():
        _run_git(openclaw_dir, "config", "user.name", "OpenClaw Config VCS")
    email = _run_git(openclaw_dir, "config", "--get", "user.email", check=False)
    if email.returncode != 0 or not email.stdout.strip():
        _run_git(openclaw_dir, "config", "user.email", "openclaw-config@localhost")


def _load_openclaw_and_secrets(openclaw_dir: Path) -> tuple[dict[str, Any] | None, str | None, list[tuple[str, str]]]:
    secrets = collect_env_secrets(openclaw_dir / ".env")
    cfg_path = openclaw_dir / "openclaw.json"
    if not cfg_path.is_file():
        return None, None, secrets
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    sanitized, cfg_secrets = sanitize_config_with_secrets(raw)
    secrets.extend(cfg_secrets)
    sanitized_text = json.dumps(sanitized, ensure_ascii=False, indent=2) + "\n"
    return sanitized, sanitized_text, secrets


def _existing_trackables(openclaw_dir: Path) -> list[str]:
    return [rel for rel in TRACKED_CANDIDATES if (openclaw_dir / rel).is_file()]


def write_vcs_artifacts(openclaw_dir: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """Write .gitignore, pre-commit hook, and openclaw.sanitized.json."""
    gitignore_text = "\n".join(GITIGNORE_ENTRIES) + "\n"
    _atomic_write(openclaw_dir / ".gitignore", gitignore_text, 0o644)

    hooks_dir = openclaw_dir / ".git" / "hooks"
    if hooks_dir.parent.is_dir():
        hooks_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(hooks_dir / "pre-commit", PRE_COMMIT_HOOK, 0o755)

    _, sanitized_text, secrets = _load_openclaw_and_secrets(openclaw_dir)
    if sanitized_text is not None:
        _atomic_write(openclaw_dir / "openclaw.sanitized.json", sanitized_text, 0o600)

    return secrets, _existing_trackables(openclaw_dir)


def run_init_or_commit(
    openclaw_dir: Path,
    *,
    init_repo: bool,
    commit: bool,
    message: str | None = None,
) -> dict[str, Any]:
    openclaw_dir = openclaw_dir.expanduser().resolve()
    if not openclaw_dir.is_dir():
        return {"passed": False, "error": f"OpenClaw directory does not exist: {openclaw_dir}"}

    git_dir = openclaw_dir / ".git"
    initialized_now = False
    if not git_dir.is_dir():
        if not init_repo:
            return {"passed": False, "error": f"Git repository not initialized in {openclaw_dir}; run with --init"}
        _run_git(openclaw_dir, "init")
        initialized_now = True

    _ensure_git_identity(openclaw_dir)
    secrets, trackables = write_vcs_artifacts(openclaw_dir)

    tracked_existing = _run_git(openclaw_dir, "ls-files", check=False).stdout.splitlines()
    files_to_scan = sorted(set(tracked_existing) | set(trackables))
    leaks = scan_files_for_leaks(openclaw_dir, files_to_scan, secrets)
    if leaks:
        return {
            "passed": False,
            "initialized": initialized_now,
            "committed": False,
            "leaks": leaks,
            "error": "Secret leak check failed before staging",
        }

    if trackables:
        _run_git(openclaw_dir, "add", "--", *trackables)
    removed_tracked = [p for p in tracked_existing if p and not (openclaw_dir / p).exists()]
    if removed_tracked:
        _run_git(openclaw_dir, "rm", "--cached", "--ignore-unmatch", "--", *removed_tracked)

    staged = [p for p in _run_git(openclaw_dir, "diff", "--cached", "--name-only").stdout.splitlines() if p]
    staged_leaks = scan_files_for_leaks(openclaw_dir, staged, secrets)
    if staged_leaks:
        _run_git(openclaw_dir, "reset", "HEAD", "--", *staged, check=False)
        return {
            "passed": False,
            "initialized": initialized_now,
            "committed": False,
            "leaks": staged_leaks,
            "error": "Secret leak check failed on staged files",
        }

    committed = False
    commit_sha: str | None = None
    if (init_repo or commit) and staged:
        commit_msg = message or (
            "chore(openclaw): initialize gateway configuration version control"
            if initialized_now
            else "chore(openclaw): snapshot sanitized gateway configuration"
        )
        res = _run_git(openclaw_dir, "commit", "-m", commit_msg, check=False)
        if res.returncode != 0:
            return {
                "passed": False,
                "initialized": initialized_now,
                "committed": False,
                "error": f"git commit failed: {(res.stderr or res.stdout).strip()}",
            }
        committed = True
        head = _run_git(openclaw_dir, "rev-parse", "HEAD", check=False)
        commit_sha = head.stdout.strip() if head.returncode == 0 else None
    else:
        head = _run_git(openclaw_dir, "rev-parse", "HEAD", check=False)
        commit_sha = head.stdout.strip() if head.returncode == 0 else None

    return {
        "passed": True,
        "initialized": initialized_now,
        "committed": committed,
        "commit": commit_sha,
        "tracked_files": sorted(
            p for p in _run_git(openclaw_dir, "ls-files", check=False).stdout.splitlines() if p
        ),
        "secrets_redacted_count": len(secrets),
        "leaks": [],
    }


def run_check(openclaw_dir: Path) -> dict[str, Any]:
    openclaw_dir = openclaw_dir.expanduser().resolve()
    errors: list[str] = []

    if not (openclaw_dir / ".git").is_dir():
        errors.append(f"Git repository missing at {openclaw_dir / '.git'}")
        return {"passed": False, "errors": errors, "tracked_files": [], "leaks": []}

    head = _run_git(openclaw_dir, "rev-parse", "--verify", "HEAD", check=False)
    if head.returncode != 0:
        errors.append("Git repository has no commits (HEAD missing)")

    gitignore_path = openclaw_dir / ".gitignore"
    if not gitignore_path.is_file():
        errors.append(".gitignore missing")
    else:
        existing_lines = {line.strip() for line in gitignore_path.read_text(encoding="utf-8").splitlines()}
        missing_rules = [rule for rule in REQUIRED_GITIGNORE_RULES if rule not in existing_lines]
        if missing_rules:
            errors.append(f".gitignore missing required rules: {', '.join(missing_rules[:10])}")

    hook_path = openclaw_dir / ".git" / "hooks" / "pre-commit"
    if not hook_path.is_file() or not os.access(hook_path, os.X_OK):
        errors.append("executable .git/hooks/pre-commit missing")

    _, expected_sanitized, secrets = _load_openclaw_and_secrets(openclaw_dir)
    sanitized_path = openclaw_dir / "openclaw.sanitized.json"
    if expected_sanitized is not None:
        if not sanitized_path.is_file():
            errors.append("openclaw.sanitized.json missing")
        else:
            actual = sanitized_path.read_text(encoding="utf-8")
            if actual != expected_sanitized:
                errors.append("openclaw.sanitized.json is out of date with openclaw.json")

    tracked_files = sorted(
        p for p in _run_git(openclaw_dir, "ls-files", check=False).stdout.splitlines() if p
    )
    if not tracked_files:
        errors.append("no files tracked in git index")

    leaks = scan_files_for_leaks(openclaw_dir, tracked_files, secrets)
    errors.extend(leaks)

    dirty = _run_git(openclaw_dir, "status", "--porcelain", "--untracked-files=no", check=False)
    dirty_lines = [line.strip() for line in dirty.stdout.splitlines() if line.strip()]
    if dirty_lines:
        errors.append(f"uncommitted changes in tracked files: {', '.join(dirty_lines[:10])}")

    return {
        "passed": len(errors) == 0,
        "commit": head.stdout.strip() if head.returncode == 0 else None,
        "tracked_files": tracked_files,
        "secrets_checked_count": len(secrets),
        "leaks": leaks,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--openclaw-dir",
        type=Path,
        default=Path.home() / ".openclaw",
        help="Path to the OpenClaw state directory (default: ~/.openclaw)",
    )
    parser.add_argument("--init", action="store_true", help="Initialize Git VCS, write guards, and commit")
    parser.add_argument("--commit", action="store_true", help="Refresh sanitized config and commit changes")
    parser.add_argument("--check", action="store_true", help="Verify Git VCS, guards, and zero secret leaks")
    parser.add_argument("--message", help="Custom git commit message")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args(argv)

    if args.init or args.commit:
        result = run_init_or_commit(
            args.openclaw_dir,
            init_repo=args.init,
            commit=args.commit,
            message=args.message,
        )
        if args.check and result.get("passed"):
            result = run_check(args.openclaw_dir)
    else:
        result = run_check(args.openclaw_dir)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK" if result.get("passed") else "FAIL"
        print(f"[version_config] {status}")
        if result.get("error"):
            print(f"  error: {result['error']}", file=sys.stderr)
        for err in result.get("errors", []):
            print(f"  - {err}", file=sys.stderr)
        for leak in result.get("leaks", []):
            print(f"  - LEAK: {leak}", file=sys.stderr)

    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
