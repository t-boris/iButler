"""OpenClaw cron job client: list, update message, verify read-back, and read-only drift checks."""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

from .state import sha256_bytes

_NVM_VERSION_RE = re.compile(r"^v(\d+)\.(\d+)(?:\.(\d+))?$")
_RUNTIME_SCHEMA = 1


class OpenClawCronError(RuntimeError):
    """Raised when OpenClaw cron inspection, edit, or verification fails."""


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _normalize_node_bin(raw: object, *, home: Path) -> Path | None:
    if not isinstance(raw, (str, Path)):
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.startswith("~/"):
        path = home / text[2:]
    elif text == "~":
        path = home
    else:
        path = Path(text).expanduser()
    if not path.is_absolute():
        return None
    return path.parent if (path.name == "node" or path.is_file()) else path


def _nvm_node_rank(name: str) -> tuple[int, int, int, int] | None:
    match = _NVM_VERSION_RE.fullmatch(name)
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)
    if (major == 24 and minor >= 16) or (major == 26 and minor >= 1):
        return (2, major, minor, patch)
    if major == 22:
        return (1, major, minor, patch)
    return None


def resolve_node_bin_dir(home: Path, env: Mapping[str, str] | None = None) -> Path | None:
    source = os.environ if env is None else env
    base = Path(home).expanduser().resolve()

    override = _normalize_node_bin(source.get("BUTLER_NODE_BIN"), home=base)
    if override is not None:
        return override

    cfg_override = source.get("BUTLER_RUNTIME_CONFIG", "").strip()
    cfg_path = Path(cfg_override).expanduser() if cfg_override else (base / ".local/share/butler-core/runtime.json")
    try:
        if not cfg_path.is_symlink() and cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and (raw.get("schema") is None or (type(raw.get("schema")) is int and raw.get("schema") == _RUNTIME_SCHEMA)):
                configured = _normalize_node_bin(raw.get("node_bin"), home=base)
                if configured is not None and _is_executable(configured / "node"):
                    return configured
    except (OSError, ValueError):
        pass

    nvm_root = base / ".nvm/versions/node"
    candidates: list[tuple[tuple[int, int, int, int], Path]] = []
    if nvm_root.is_dir():
        for entry in nvm_root.iterdir():
            rank = _nvm_node_rank(entry.name)
            if rank is not None and _is_executable(entry / "bin/node"):
                candidates.append((rank, entry / "bin"))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    for candidate in (base / ".openclaw/tools/node/bin", base / ".nvm/current/bin"):
        if _is_executable(candidate / "node"):
            return candidate

    found = shutil.which("node", path=source.get("PATH"))
    if found:
        return Path(found).parent

    for candidate in (Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if _is_executable(candidate / "node"):
            return candidate
    return None


def build_clean_path(node_bin: Path | None, existing_path: str) -> str:
    seen: set[str] = set()
    parts: list[str] = []
    for raw in (str(node_bin) if node_bin is not None else "", "/opt/homebrew/bin", "/usr/local/bin", existing_path):
        for entry in raw.split(":"):
            entry = entry.strip()
            if entry and entry not in seen:
                seen.add(entry)
                parts.append(entry)
    return ":".join(parts)


def extract_json_payload(stdout: str) -> Any:
    """Parse JSON even when OpenClaw or Node prints non-JSON warnings before/after the payload."""
    text = stdout.strip()
    if not text:
        raise OpenClawCronError("openclaw returned empty output")
    try:
        return json.loads(text)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for index, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:
            parsed, _ = decoder.raw_decode(text[index:])
            return parsed
        except ValueError:
            continue
    raise OpenClawCronError(f"could not parse JSON from openclaw output: {text[:240]!r}")


def normalize_job(raw: dict[str, Any]) -> dict[str, Any]:
    payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
    message = payload.get("message")
    if message is None and isinstance(raw.get("message"), str):
        message = raw.get("message")
    agent_id = raw.get("agentId") or raw.get("agent") or ""
    return {
        "id": str(raw.get("id") or "").strip(),
        "agent_id": str(agent_id).strip(),
        "name": str(raw.get("name") or "").strip(),
        "message": message if isinstance(message, str) else "",
        "schedule": copy.deepcopy(raw.get("schedule")),
        "delivery": copy.deepcopy(raw.get("delivery")),
        "enabled": raw.get("enabled"),
        "raw": raw,
    }


class OpenClawCronClient:
    """Manages OpenClaw cron job prompt inspection and updates via the official OpenClaw CLI."""

    def __init__(
        self,
        *,
        home: Path,
        env: Mapping[str, str] | None = None,
        executable: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
    ) -> None:
        self.home = Path(home).expanduser().resolve()
        self.env = dict(os.environ if env is None else env)
        self.executable = executable or self.env.get("BUTLER_OPENCLAW_BIN", "").strip() or None
        self.runner = runner or subprocess.run

    def _resolve_executable(self) -> str:
        if self.executable:
            return self.executable
        found = shutil.which("openclaw", path=self.env.get("PATH"))
        if found:
            return found
        default = Path("/opt/homebrew/bin/openclaw")
        if default.is_file():
            return str(default)
        raise OpenClawCronError("openclaw executable not found (set BUTLER_OPENCLAW_BIN or ensure openclaw is on PATH)")

    def _command_env(self) -> dict[str, str]:
        env = dict(self.env)
        env["HOME"] = str(self.home)
        node_bin = resolve_node_bin_dir(self.home, env=env)
        env["PATH"] = build_clean_path(node_bin, env.get("PATH", ""))
        return env

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        cmd = [self._resolve_executable(), *args]
        try:
            done = self.runner(cmd, capture_output=True, text=True, env=self._command_env(), timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OpenClawCronError(f"failed to run {' '.join(cmd[:4])}: {exc}") from exc
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip()[-300:]
            raise OpenClawCronError(f"openclaw {' '.join(args[:3])} exited {done.returncode}: {detail}")
        return done

    def list_jobs(self) -> list[dict[str, Any]]:
        done = self._run("cron", "list", "--all", "--json")
        parsed = extract_json_payload(done.stdout)
        if isinstance(parsed, dict):
            jobs_raw = parsed.get("jobs", [])
        elif isinstance(parsed, list):
            jobs_raw = parsed
        else:
            raise OpenClawCronError("unexpected JSON shape from `openclaw cron list --all --json`")
        if not isinstance(jobs_raw, list):
            raise OpenClawCronError("`jobs` field from `openclaw cron list --all --json` is not a list")
        return [normalize_job(item) for item in jobs_raw if isinstance(item, dict)]

    @staticmethod
    def find_job(jobs: list[dict[str, Any]], *, agent_id: str, name: str) -> dict[str, Any] | None:
        matches = [job for job in jobs if job["agent_id"] == agent_id and job["name"] == name]
        if len(matches) > 1:
            ids = ", ".join(job["id"] for job in matches)
            raise OpenClawCronError(f"multiple OpenClaw cron jobs matched {agent_id}/{name}: {ids}")
        return matches[0] if matches else None

    def edit_message(self, job_id: str, message: str) -> None:
        self._run("cron", "edit", job_id, "--message", message)

    def update_and_verify_jobs(
        self,
        cron_specs: list[dict[str, Any]],
        rendered_prompts: Mapping[str, str],
    ) -> dict[str, dict[str, Any]]:
        """Update stored messages for all managed jobs and verify read-back, schedule, and delivery."""
        if not cron_specs:
            return {}

        before_jobs = self.list_jobs()
        missing: list[str] = []
        pre_state: dict[str, dict[str, Any]] = {}

        for spec in cron_specs:
            agent_id, name = spec["agent_id"], spec["name"]
            job = self.find_job(before_jobs, agent_id=agent_id, name=name)
            if job is None or not job["id"]:
                missing.append(f"{agent_id}/{name}")
            else:
                pre_state[f"{agent_id}:{name}"] = job

        if missing:
            raise OpenClawCronError("required OpenClaw cron job(s) missing: " + ", ".join(missing))

        for spec in cron_specs:
            key = f"{spec['agent_id']}:{spec['name']}"
            expected_text = rendered_prompts[spec["prompt_target"]]
            self.edit_message(pre_state[key]["id"], expected_text)

        after_jobs = self.list_jobs()
        recorded: dict[str, dict[str, Any]] = {}
        failures: list[str] = []

        for spec in cron_specs:
            agent_id, name = spec["agent_id"], spec["name"]
            key = f"{agent_id}:{name}"
            pre = pre_state[key]
            post = self.find_job(after_jobs, agent_id=agent_id, name=name)
            if post is None:
                failures.append(f"{agent_id}/{name} disappeared after edit")
                continue
            if post["id"] != pre["id"]:
                failures.append(f"{agent_id}/{name} changed id from {pre['id']} to {post['id']}")
                continue
            expected_text = rendered_prompts[spec["prompt_target"]]
            if post["message"].strip() != expected_text.strip():
                failures.append(f"{agent_id}/{name} stored message does not match rendered prompt after edit")
                continue
            if post["schedule"] != pre["schedule"]:
                failures.append(f"{agent_id}/{name} schedule changed during prompt update")
                continue
            if post["delivery"] != pre["delivery"]:
                failures.append(f"{agent_id}/{name} delivery settings changed during prompt update")
                continue
            recorded[key] = {
                "id": post["id"],
                "agent_id": agent_id,
                "name": name,
                "prompt_target": spec["prompt_target"],
                "prompt_sha256": sha256_bytes(expected_text.encode("utf-8")),
                "schedule": post["schedule"],
                "delivery": post["delivery"],
            }

        if failures:
            raise OpenClawCronError("OpenClaw cron verification failed: " + "; ".join(failures))
        return recorded

    def check_jobs_drift(
        self,
        cron_specs: list[dict[str, Any]],
        expected_prompts: Mapping[str, str],
    ) -> dict[str, Any]:
        """Strictly read-only check comparing live OpenClaw cron jobs against expected prompts."""
        if not cron_specs:
            return {"checked": 0, "missing_jobs": [], "message_mismatches": [], "error": None}
        try:
            live_jobs = self.list_jobs()
        except OpenClawCronError as exc:
            return {
                "checked": len(cron_specs),
                "missing_jobs": [],
                "message_mismatches": [],
                "error": str(exc),
            }

        missing_jobs: list[dict[str, Any]] = []
        message_mismatches: list[dict[str, Any]] = []

        for spec in cron_specs:
            agent_id, name = spec["agent_id"], spec["name"]
            prompt_target = spec["prompt_target"]
            expected_text = expected_prompts[prompt_target]
            try:
                job = self.find_job(live_jobs, agent_id=agent_id, name=name)
            except OpenClawCronError as exc:
                message_mismatches.append({
                    "agent_id": agent_id,
                    "name": name,
                    "prompt_target": prompt_target,
                    "error": str(exc),
                })
                continue
            if job is None:
                missing_jobs.append({
                    "agent_id": agent_id,
                    "name": name,
                    "prompt_target": prompt_target,
                })
                continue
            if job["message"].strip() != expected_text.strip():
                message_mismatches.append({
                    "id": job["id"],
                    "agent_id": agent_id,
                    "name": name,
                    "prompt_target": prompt_target,
                    "expected_sha256": sha256_bytes(expected_text.strip().encode("utf-8")),
                    "actual_sha256": sha256_bytes(job["message"].strip().encode("utf-8")),
                })

        return {
            "checked": len(cron_specs),
            "missing_jobs": missing_jobs,
            "message_mismatches": message_mismatches,
            "error": None,
        }
