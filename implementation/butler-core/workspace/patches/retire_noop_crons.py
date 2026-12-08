#!/usr/bin/env python3
"""BUG-037: assertion-guarded retirement of three token-burning no-op / deterministic OpenClaw cron jobs.

All three jobs in ``~/.openclaw/cron/jobs.json`` spend ~2.1M LLM tokens/month without
needing an LLM turn:

1. ``Memory Dreaming Promotion`` (``1551829c-32c6-4402-b355-6599c90a4767``): orphaned no-op
   because ``plugins.entries.memory-core.enabled`` is ``false`` in ``~/.openclaw/openclaw.json``.
2. ``lessons-daily-auto-confirm`` (``18f50715-4bf0-4dda-a439-ac562c414576``): runs a full LLM
   ``agentTurn`` solely to invoke ``bin/butler-bootstrap`` and answer ``NO_REPLY``; now handled
   with zero tokens by ``butler-core`` ``System3.refresh_context()``.
3. ``lessons-weekly-decay`` (``d91d9231-4528-4922-82ab-40f57bb20def``): runs a full LLM
   ``agentTurn`` solely to invoke ``bin/butler-lesson decay --days 30`` and
   ``bin/butler-bootstrap`` and answer ``NO_REPLY``; now handled with zero tokens by
   ``butler-core`` ``System3.decay_lessons()``.

Because the OpenClaw gateway does not hot-reload manual edits to ``jobs.json``, ``--apply``
creates a dated backup of ``jobs.json`` first (never overwriting an existing same-day backup)
and retires each verified job through ``openclaw cron rm <id>``, then re-checks ``jobs.json``.

Usage (read-only unless ``--apply``):
    retire_noop_crons.py                                  # check live cron registry (read-only)
    retire_noop_crons.py --jobs FILE --openclaw-config F  # check alternate files (read-only)
    retire_noop_crons.py --apply                          # backup + openclaw cron rm <id>

Exit codes:
    0 = already clean (none of the three jobs remain active) or cleanly retired
    1 = retirement needed (read-only check printed the jobs and commands; nothing changed)
    2 = unexpected shape, failed safety assertion, or CLI failure (nothing retired safely)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_JOBS = Path.home() / ".openclaw/cron/jobs.json"
DEFAULT_OPENCLAW_CONFIG = Path.home() / ".openclaw/openclaw.json"

DREAMING_ID = "1551829c-32c6-4402-b355-6599c90a4767"
DREAMING_NAME = "Memory Dreaming Promotion"
DREAMING_MESSAGE = "__openclaw_memory_core_short_term_promotion_dream__"

DAILY_ID = "18f50715-4bf0-4dda-a439-ac562c414576"
DAILY_NAME = "lessons-daily-auto-confirm"
DAILY_PROMPT_RE = re.compile(
    r"^\s*Daily lessons context refresh\.\s+"
    r"Run:\s*`Bash:\s*(?:[^\s`]+/)?bin/butler-bootstrap`\s*"
    r"\(rebuild state/CURRENT-CONTEXT\.md so the next session sees the current top lessons\)\s+"
    r"Silent job\. End your reply with exactly `NO_REPLY` and nothing else\.\s*$"
)

WEEKLY_ID = "d91d9231-4528-4922-82ab-40f57bb20def"
WEEKLY_NAME = "lessons-weekly-decay"
WEEKLY_PROMPT_RE = re.compile(
    r"^\s*Weekly maintenance: lessons decay\.\s+"
    r"Run these two commands:\s+"
    r"1\.\s*`Bash:\s*(?:[^\s`]+/)?bin/butler-lesson decay --days 30`\s*"
    r"\(priority-1 for lessons not used in 30 days; floor at 0\)\s+"
    r"2\.\s*`Bash:\s*(?:[^\s`]+/)?bin/butler-bootstrap`\s*"
    r"\(rebuild state/CURRENT-CONTEXT\.md so the next session sees the current top lessons\)\s+"
    r"Silent job\. End your reply with exactly `NO_REPLY` and nothing else\.\s*$"
)

_NVM_V22_RE = re.compile(r"^v22\.(\d+)(?:\.(\d+))?$")


class UnexpectedShape(AssertionError):
    """The registry or config failed a safety assertion; nothing is changed."""


class RetirementError(RuntimeError):
    """The ``openclaw cron rm`` step failed or did not remove the expected jobs."""


def _read_json_dict(path: Path, label: str) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        raise UnexpectedShape(f"cannot read {label} ({path}): {error}") from None
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise UnexpectedShape(f"invalid JSON in {label} ({path}): {error}") from None
    if not isinstance(data, dict):
        raise UnexpectedShape(f"expected JSON object in {label} ({path})")
    return data


def _memory_core_disabled(config: dict) -> bool:
    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        return False
    entries = plugins.get("entries")
    if not isinstance(entries, dict):
        return False
    entry = entries.get("memory-core")
    return isinstance(entry, dict) and entry.get("enabled") is False


def _delivery_is_silent(job: dict) -> bool:
    delivery = job.get("delivery")
    if delivery is None:
        return True
    if not isinstance(delivery, dict):
        return False
    return delivery.get("mode", "none") == "none"


def _evaluate_job(job: dict, config: dict) -> dict | None:
    """Return retirement entry for a verified BUG-037 job, None for unrelated/disabled jobs, or raise UnexpectedShape."""
    if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not job["id"].strip():
        raise UnexpectedShape("every entry in jobs.json must be an object with a non-empty string 'id'")
    if job.get("enabled") is False:
        return None

    job_id = job["id"]
    name = job.get("name") or ""
    payload = job.get("payload")
    payload_kind = payload.get("kind") if isinstance(payload, dict) else None
    message = payload.get("message") if isinstance(payload, dict) else None

    # 1. Memory Dreaming Promotion (orphaned when plugins.entries.memory-core.enabled is false)
    if job_id == DREAMING_ID or name == DREAMING_NAME or message == DREAMING_MESSAGE:
        if not _memory_core_disabled(config):
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: plugins.entries.memory-core.enabled is not false in openclaw.json"
            )
        if payload_kind != "agentTurn" or message != DREAMING_MESSAGE:
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: payload message was customized or has unexpected shape"
            )
        if not _delivery_is_silent(job):
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: delivery mode is not 'none'"
            )
        return {
            "id": job_id,
            "name": name or DREAMING_NAME,
            "rule": "memory-dreaming-promotion",
            "reason": "orphaned no-op (plugins.entries.memory-core.enabled is false in openclaw.json)",
        }

    # 2. lessons-daily-auto-confirm (pure butler-bootstrap + NO_REPLY)
    if job_id == DAILY_ID or name == DAILY_NAME:
        if job.get("agentId") != "butler":
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: expected agentId 'butler', got {job.get('agentId')!r}"
            )
        if payload_kind != "agentTurn" or not isinstance(message, str) or not DAILY_PROMPT_RE.fullmatch(message):
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: prompt does not match the known pure butler-bootstrap + NO_REPLY job"
            )
        if not _delivery_is_silent(job):
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: delivery mode is not 'none'"
            )
        return {
            "id": job_id,
            "name": name or DAILY_NAME,
            "rule": "lessons-daily-auto-confirm",
            "reason": "deterministic butler-bootstrap refresh moved to butler-core System3 (zero tokens)",
        }

    # 3. lessons-weekly-decay (pure butler-lesson decay --days 30 + butler-bootstrap + NO_REPLY)
    if job_id == WEEKLY_ID or name == WEEKLY_NAME:
        if job.get("agentId") != "butler":
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: expected agentId 'butler', got {job.get('agentId')!r}"
            )
        if payload_kind != "agentTurn" or not isinstance(message, str) or not WEEKLY_PROMPT_RE.fullmatch(message):
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: prompt does not match the known pure butler-lesson decay + butler-bootstrap + NO_REPLY job"
            )
        if not _delivery_is_silent(job):
            raise UnexpectedShape(
                f"refusing to retire {name or job_id!r}: delivery mode is not 'none'"
            )
        return {
            "id": job_id,
            "name": name or WEEKLY_NAME,
            "rule": "lessons-weekly-decay",
            "reason": "deterministic butler-lesson decay + butler-bootstrap moved to butler-core System3 (zero tokens)",
        }

    return None


def inspect_jobs(jobs_path: Path | str = DEFAULT_JOBS,
                 openclaw_config_path: Path | str = DEFAULT_OPENCLAW_CONFIG) -> list[dict]:
    """Validate both files and return the list of verified BUG-037 jobs eligible for retirement."""
    jobs_doc = _read_json_dict(Path(jobs_path), "jobs.json")
    config_doc = _read_json_dict(Path(openclaw_config_path), "openclaw.json")
    jobs = jobs_doc.get("jobs")
    if not isinstance(jobs, list):
        raise UnexpectedShape(f"expected 'jobs' list in {jobs_path}")
    matched: list[dict] = []
    for job in jobs:
        entry = _evaluate_job(job, config_doc)
        if entry is not None:
            matched.append(entry)
    return matched


def find_openclaw() -> str:
    """Locate the ``openclaw`` CLI dynamically without hard-coding user paths or Node versions."""
    found = shutil.which("openclaw")
    if found:
        return found
    for candidate in (Path("/opt/homebrew/bin/openclaw"), Path("/usr/local/bin/openclaw")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    nvm_root = Path.home() / ".nvm/versions/node"
    if nvm_root.is_dir():
        candidates: list[tuple[tuple[int, int], str]] = []
        for entry in nvm_root.iterdir():
            match = _NVM_V22_RE.fullmatch(entry.name)
            if not match:
                continue
            exe = entry / "bin/openclaw"
            if exe.is_file() and os.access(exe, os.X_OK):
                candidates.append(((int(match.group(1)), int(match.group(2) or 0)), str(exe)))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1]
    return "openclaw"


def _command_env(executable: str) -> dict[str, str]:
    env = dict(os.environ)
    exe_path = Path(executable)
    if exe_path.is_absolute():
        parent = str(exe_path.parent)
        current = env.get("PATH", "/usr/bin:/bin")
        parts = [p for p in current.split(":") if p and p != parent]
        env["PATH"] = ":".join([parent, *parts])
    return env


def retire_jobs(jobs_path: Path | str = DEFAULT_JOBS,
                openclaw_config_path: Path | str = DEFAULT_OPENCLAW_CONFIG,
                *, openclaw_bin: str | None = None, runner=subprocess.run,
                today: dt.date | None = None) -> dict:
    """Back up ``jobs.json`` (refusing to overwrite a same-day backup) and remove each verified job via ``openclaw cron rm``."""
    jobs_file = Path(jobs_path)
    config_file = Path(openclaw_config_path)
    plan = inspect_jobs(jobs_file, config_file)
    if not plan:
        return {"status": "clean", "backup": None, "retired": []}

    stamp = (today or dt.date.today()).isoformat()
    backup = jobs_file.with_name(f"{jobs_file.name}.bak-bug037-{stamp}")
    if backup.exists():
        raise UnexpectedShape(f"{backup} already exists; refusing to overwrite a backup")

    exe = openclaw_bin or find_openclaw()
    env = _command_env(exe)
    shutil.copy2(jobs_file, backup)

    retired: list[dict] = []
    for job in plan:
        cmd = [exe, "cron", "rm", job["id"]]
        try:
            done = runner(cmd, capture_output=True, text=True, timeout=60, env=env)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RetirementError(f"failed to run {' '.join(cmd)}: {type(error).__name__}: {error}") from None
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip()[-200:]
            raise RetirementError(
                f"{' '.join(cmd)} exited {done.returncode}" + (f": {detail}" if detail else "")
            )
        retired.append(job)

    remaining = inspect_jobs(jobs_file, config_file)
    if remaining:
        left = ", ".join(f"{j['name']} ({j['id']})" for j in remaining)
        raise RetirementError(f"jobs still active after openclaw cron rm: {left}")

    return {"status": "retired", "backup": backup, "retired": retired}


def main(argv=None, *, runner=subprocess.run, today: dt.date | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--jobs", default=str(DEFAULT_JOBS), help="OpenClaw cron jobs.json to inspect")
    parser.add_argument("--openclaw-config", default=str(DEFAULT_OPENCLAW_CONFIG),
                        help="openclaw.json used to verify plugins.entries.memory-core.enabled")
    parser.add_argument("--apply", action="store_true",
                        help="back up jobs.json and retire verified jobs via `openclaw cron rm`; default is read-only")
    parser.add_argument("--openclaw-bin", default=None, help="explicit path to the openclaw CLI executable")
    args = parser.parse_args(argv)

    jobs_file = Path(args.jobs)
    config_file = Path(args.openclaw_config)
    try:
        plan = inspect_jobs(jobs_file, config_file)
    except UnexpectedShape as error:
        print(f"unexpected: {error}", file=sys.stderr)
        return 2

    if not plan:
        print(f"{jobs_file}: already clean (no BUG-037 no-op/token-burning cron jobs active)")
        return 0

    if not args.apply:
        print(f"{jobs_file}: retirement needed for {len(plan)} job(s):")
        for job in plan:
            print(f"  - {job['name']} ({job['id']}): {job['reason']}")
            print(f"    openclaw cron rm {job['id']}")
        print("run with --apply to back up jobs.json and retire these jobs")
        return 1

    try:
        outcome = retire_jobs(jobs_file, config_file, openclaw_bin=args.openclaw_bin, runner=runner, today=today)
    except (UnexpectedShape, RetirementError, OSError) as error:
        print(f"unexpected: {error}", file=sys.stderr)
        return 2

    print(f"{jobs_file}: retired {len(outcome['retired'])} job(s); backup {outcome['backup']}")
    for job in outcome["retired"]:
        print(f"  - retired {job['name']} ({job['id']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
