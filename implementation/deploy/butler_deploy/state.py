"""Deployment record persistence, backup snapshots, and atomic file installation."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def default_state_dir(home: Path) -> Path:
    return Path(home).expanduser().resolve() / ".local/share/butler-deploy"


def record_path(state_dir: Path, release_id: str) -> Path:
    return Path(state_dir).expanduser().resolve() / "releases" / f"{release_id}.json"


def load_record(state_dir: Path, release_id: str) -> dict[str, Any] | None:
    """Read a deployment record without modifying disk."""
    path = record_path(state_dir, release_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "schema_version": 1,
            "release": release_id,
            "status": "incomplete",
            "verified": False,
            "error": f"corrupt deployment record at {path}",
        }
    return data if isinstance(data, dict) else {
        "schema_version": 1,
        "release": release_id,
        "status": "incomplete",
        "verified": False,
        "error": f"invalid deployment record shape at {path}",
    }


def atomic_write_bytes(path: Path, content: bytes, mode: int = 0o644) -> str:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return sha256_bytes(content)


def atomic_write_json(path: Path, payload: Any, mode: int = 0o600) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, encoded, mode=mode)


def create_backup_dir(state_dir: Path, release_id: str, commit_sha: str) -> Path:
    root = Path(state_dir).expanduser().resolve() / "backups"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base_name = f"{release_id}-{stamp}-{commit_sha[:12]}"
    candidate = root / base_name
    suffix = 2
    while candidate.exists():
        candidate = root / f"{base_name}-{suffix}"
        suffix += 1
    candidate.mkdir(parents=True, exist_ok=False, mode=0o700)
    return candidate


def backup_target(home: Path, target_rel: str, backup_dir: Path) -> str | None:
    """Copy an existing target file or directory into ``backup_dir`` before modification."""
    source = Path(home).expanduser().resolve() / target_rel
    if not source.exists() and not source.is_symlink():
        return None
    dest = Path(backup_dir) / target_rel
    if dest.exists() or dest.is_symlink():
        return target_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink():
        dest.symlink_to(os.readlink(source))
    elif source.is_dir():
        shutil.copytree(source, dest, symlinks=True)
    else:
        shutil.copy2(source, dest)
    return target_rel


def begin_deployment(
    state_dir: Path,
    release_id: str,
    *,
    attempt_commit: str,
    authorized_by: str,
    backup_dir: Path,
    previous_record: dict[str, Any] | None,
) -> dict[str, Any]:
    """Persist ``in_progress`` before touching any target, retaining the last verified baseline."""
    prev_verified_commit = None
    prev_verified_assets: dict[str, Any] = {}
    prev_verified_crons: dict[str, Any] = {}
    prev_verified_runtime: dict[str, Any] = {}

    if isinstance(previous_record, dict):
        if previous_record.get("status") == "verified" and previous_record.get("verified") is True:
            prev_verified_commit = previous_record.get("commit")
            prev_verified_assets = dict(previous_record.get("assets") or {})
            prev_verified_crons = dict(previous_record.get("cron_jobs") or {})
            prev_verified_runtime = dict(previous_record.get("runtime") or {})
        else:
            prev_verified_commit = previous_record.get("previous_verified_commit")
            prev_verified_assets = dict(previous_record.get("previous_verified_assets") or {})
            prev_verified_crons = dict(previous_record.get("previous_verified_cron_jobs") or {})
            prev_verified_runtime = dict(previous_record.get("previous_verified_runtime") or {})

    record: dict[str, Any] = {
        "schema_version": 1,
        "release": release_id,
        "status": "in_progress",
        "verified": False,
        "commit": None,
        "attempt_commit": attempt_commit,
        "authorized_by": authorized_by,
        "started_at": utc_now(),
        "backup_dir": str(backup_dir),
        "previous_verified_commit": prev_verified_commit,
        "previous_verified_assets": prev_verified_assets,
        "previous_verified_cron_jobs": prev_verified_crons,
        "previous_verified_runtime": prev_verified_runtime,
    }
    atomic_write_json(record_path(state_dir, release_id), record, mode=0o600)
    return record


def mark_incomplete(
    state_dir: Path,
    release_id: str,
    record: dict[str, Any],
    *,
    error: str,
    stage: str,
    installed_targets: list[str] | None = None,
) -> dict[str, Any]:
    updated = dict(record)
    updated["status"] = "incomplete"
    updated["verified"] = False
    updated["commit"] = None
    updated["failed_stage"] = stage
    updated["error"] = error
    updated["failed_at"] = utc_now()
    if installed_targets is not None:
        updated["partial_installed_targets"] = sorted(installed_targets)
    atomic_write_json(record_path(state_dir, release_id), updated, mode=0o600)
    return updated


def mark_verified(
    state_dir: Path,
    release_id: str,
    record: dict[str, Any],
    *,
    commit: str,
    assets: dict[str, Any],
    cron_jobs: dict[str, Any],
    runtime: dict[str, Any],
    verification: dict[str, Any],
) -> dict[str, Any]:
    updated: dict[str, Any] = {
        "schema_version": 1,
        "release": release_id,
        "status": "verified",
        "verified": True,
        "commit": commit,
        "attempt_commit": commit,
        "authorized_by": record.get("authorized_by"),
        "started_at": record.get("started_at"),
        "verified_at": utc_now(),
        "backup_dir": record.get("backup_dir"),
        "previous_verified_commit": record.get("previous_verified_commit"),
        "assets": assets,
        "cron_jobs": cron_jobs,
        "runtime": runtime,
        "verification": verification,
    }
    atomic_write_json(record_path(state_dir, release_id), updated, mode=0o600)
    return updated
