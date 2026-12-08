"""Common lifecycle orchestrator for deploy, drift, and status across all four releases."""
from __future__ import annotations

import json
import os
import signal
import stat
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

from .drift import _is_leftover_candidate, check_drift
from .git_source import export_commit, resolve_commit
from .manifest import (
    SHARED_RENDERER_SOURCE,
    SHARED_RENDERER_TARGETS,
    all_owned_targets,
    all_preserved_patterns,
    load_manifest_for_root,
    parse_mode,
    path_is_preserved,
    release_spec,
    validate_manifest,
)
from .openclaw_cron import OpenClawCronClient
from .runtime_adapters import SystemRuntimeAdapter
from .state import (
    atomic_write_bytes,
    backup_target,
    begin_deployment,
    create_backup_dir,
    default_state_dir,
    load_record,
    mark_incomplete,
    mark_verified,
    sha256_bytes,
    sha256_file,
)
from .templates import render_bytes, resolve_host_values


class AuthorizationError(PermissionError):
    """Raised when a mutating deployment is attempted without explicit owner authorization."""


class VerificationError(RuntimeError):
    """Raised when post-install verification fails."""


class _DeploymentInterrupted(BaseException):
    """Raised on SIGINT/SIGTERM during deployment so the record is marked incomplete."""


def _normalize_authorization(authorize: str | None) -> str:
    text = str(authorize or "").strip()
    if not text:
        raise AuthorizationError(
            "production deployment requires explicit owner authorization via --authorize \"<owner-approval>\""
        )
    return text


def get_status(
    release_id: str,
    *,
    home: Path,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Strictly read-only status summary of a release's deployment record."""
    resolved_home = Path(home).expanduser().resolve()
    resolved_state = default_state_dir(resolved_home) if state_dir is None else Path(state_dir).expanduser().resolve()
    record = load_record(resolved_state, release_id)
    if record is None:
        return {
            "release": release_id,
            "installed": False,
            "status": "uninstalled",
            "verified": False,
            "commit": None,
            "state_dir": str(resolved_state),
        }
    return {
        "release": release_id,
        "installed": True,
        "status": record.get("status"),
        "verified": bool(record.get("verified")),
        "commit": record.get("commit"),
        "attempt_commit": record.get("attempt_commit"),
        "previous_verified_commit": record.get("previous_verified_commit"),
        "authorized_by": record.get("authorized_by"),
        "started_at": record.get("started_at"),
        "verified_at": record.get("verified_at"),
        "failed_at": record.get("failed_at"),
        "failed_stage": record.get("failed_stage"),
        "error": record.get("error"),
        "backup_dir": record.get("backup_dir"),
        "asset_count": len(record.get("assets") or {}),
        "cron_job_count": len(record.get("cron_jobs") or {}),
        "runtime": record.get("runtime") or {},
        "verification": record.get("verification") or {},
        "state_dir": str(resolved_state),
    }


def run_drift(
    release_id: str,
    *,
    repo_root: Path,
    home: Path,
    state_dir: Path | None = None,
    compare_ref: str = "HEAD",
    env: Mapping[str, str] | None = None,
    cron_client: OpenClawCronClient | None = None,
    runtime_adapter: SystemRuntimeAdapter | None = None,
) -> dict[str, Any]:
    resolved_home = Path(home).expanduser().resolve()
    resolved_state = default_state_dir(resolved_home) if state_dir is None else Path(state_dir).expanduser().resolve()
    return check_drift(
        release_id,
        repo_root=repo_root,
        home=resolved_home,
        state_dir=resolved_state,
        compare_ref=compare_ref,
        env=env,
        cron_client=cron_client,
        runtime_adapter=runtime_adapter,
    )


def deploy_release(
    release_id: str,
    *,
    commit_ref: str,
    authorize: str | None,
    repo_root: Path,
    home: Path,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    install_bridge: bool = False,
    prune_leftovers: bool = False,
    cron_client: OpenClawCronClient | None = None,
    runtime_adapter: SystemRuntimeAdapter | None = None,
    on_before_file_install: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Deploy one release from an exact Git commit with backup, activation, and verification.

    Never reads from the working tree; never marks a failed or interrupted deploy as verified.
    """
    authorized_by = _normalize_authorization(authorize)
    resolved_repo = Path(repo_root).expanduser().resolve()
    resolved_home = Path(home).expanduser().resolve()
    resolved_state = default_state_dir(resolved_home) if state_dir is None else Path(state_dir).expanduser().resolve()

    # 1. Resolve commit and export clean tree from Git object storage (never dirty working tree!).
    commit_sha = resolve_commit(resolved_repo, commit_ref)

    with tempfile.TemporaryDirectory(prefix=f"butler-deploy-{release_id}-") as tmp_dir:
        exported_root = export_commit(resolved_repo, commit_sha, Path(tmp_dir) / "src")

        # 2. Load & validate manifest from exported commit.
        manifest = load_manifest_for_root(exported_root)
        validate_manifest(manifest, repo_root=exported_root, check_sources=True)
        spec = release_spec(manifest, release_id)
        all_owned = set(all_owned_targets(manifest).keys())
        preserved = all_preserved_patterns(manifest)

        # 3. Pre-render ALL file assets & templates BEFORE mutating disk or state!
        host_values = resolve_host_values(resolved_home, env=env)
        prepared_files: list[dict[str, Any]] = []
        rendered_prompts: dict[str, str] = {}

        for asset in spec.get("assets", []):
            if asset.get("kind") != "file":
                continue
            source_rel = asset["source"]
            target_rel = asset["target"]
            is_template = bool(asset.get("template"))
            mode_int = parse_mode(asset["mode"])
            src_bytes = (exported_root / source_rel).read_bytes()
            rendered = render_bytes(src_bytes, is_template=is_template, values=host_values, label=source_rel)
            prepared_files.append({
                "target": target_rel,
                "source": source_rel,
                "mode": asset["mode"],
                "mode_int": mode_int,
                "template": is_template,
                "source_sha256": sha256_bytes(src_bytes),
                "rendered_bytes": rendered,
                "expected_sha256": sha256_bytes(rendered),
            })
            rendered_prompts[target_rel] = rendered.decode("utf-8", errors="replace")

        adapter = runtime_adapter or SystemRuntimeAdapter(env=env)
        cron = cron_client or OpenClawCronClient(home=resolved_home, env=env)

        # Pre-flight safety checks that must refuse cleanly BEFORE touching disk or deployment state.
        if release_id == "ambient-awareness":
            adapter.preflight_ambient(home=resolved_home)

        # 4. Create unique backup dir and record `in_progress` BEFORE mutating any live file!
        previous_record = load_record(resolved_state, release_id)
        backup_dir = create_backup_dir(resolved_state, release_id, commit_sha)
        record = begin_deployment(
            resolved_state,
            release_id,
            attempt_commit=commit_sha,
            authorized_by=authorized_by,
            backup_dir=backup_dir,
            previous_record=previous_record,
        )

        # Install signal handlers (on main thread) so SIGINT/SIGTERM marks deployment incomplete.
        prev_sigint = prev_sigterm = None
        installed_signal_handlers = False
        if threading.current_thread() is threading.main_thread():
            def _handle_signal(signum: int, _frame: Any) -> None:
                raise _DeploymentInterrupted(f"interrupted by signal {signum}")

            prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
            installed_signal_handlers = True

        stage = "install"
        installed_targets: list[str] = []
        recorded_assets: dict[str, Any] = {}
        recorded_crons: dict[str, Any] = {}
        recorded_runtime: dict[str, Any] = {}
        verification: dict[str, Any] = {}

        try:
            # ---- Stage 1: Install file assets + clean obsolete previous assets ----
            current_targets = {asset["target"] for asset in spec.get("assets", [])}
            for item in prepared_files:
                target_rel = item["target"]
                if on_before_file_install is not None:
                    on_before_file_install(target_rel)
                backup_target(resolved_home, target_rel, backup_dir)
                dest_path = resolved_home / target_rel
                written_sha = atomic_write_bytes(dest_path, item["rendered_bytes"], mode=item["mode_int"])
                installed_targets.append(target_rel)
                recorded_assets[target_rel] = {
                    "source": item["source"],
                    "source_sha256": item["source_sha256"],
                    "installed_sha256": written_sha,
                    "mode": item["mode"],
                    "template": item["template"],
                }

            # Remove obsolete files from previous_verified_assets (backed up first, never touching preserved paths!).
            removed_obsolete: list[str] = []
            prev_assets = record.get("previous_verified_assets") or {}
            if isinstance(prev_assets, dict):
                for prev_target in sorted(prev_assets.keys()):
                    if prev_target in current_targets or prev_target in all_owned or path_is_preserved(prev_target, preserved):
                        continue
                    live_obsolete = resolved_home / prev_target
                    if live_obsolete.is_file() or live_obsolete.is_symlink():
                        backup_target(resolved_home, prev_target, backup_dir)
                        live_obsolete.unlink()
                        removed_obsolete.append(prev_target)

            # Optional quarantine of unmanaged leftover files (e.g., pre-VCS `.bak-*` files) into backup_dir.
            pruned_leftovers: list[str] = []
            if prune_leftovers:
                for entry in spec.get("managed_dirs", []):
                    dir_rel = entry if isinstance(entry, str) else entry["path"]
                    scan_mode = "strict" if isinstance(entry, str) else entry.get("scan_mode", "strict")
                    live_dir = resolved_home / dir_rel
                    if not live_dir.is_dir():
                        continue
                    for child in sorted(live_dir.iterdir()):
                        if child.is_dir() or child.name == "__pycache__":
                            continue
                        rel = f"{dir_rel}/{child.name}"
                        if rel in all_owned or path_is_preserved(rel, preserved):
                            continue
                        if _is_leftover_candidate(child, child.name, scan_mode):
                            backup_target(resolved_home, rel, backup_dir)
                            child.unlink()
                            pruned_leftovers.append(rel)

            # ---- Stage 2: Release-specific activation ----
            stage = "activate"
            prev_runtime = record.get("previous_verified_runtime") or {}
            if release_id == "butler-core":
                recorded_runtime = adapter.build_and_install_core(
                    exported_root=exported_root,
                    home=resolved_home,
                    commit_sha=commit_sha,
                    backup_dir=backup_dir,
                    previous_runtime=prev_runtime,
                    install_bridge=install_bridge,
                )
            elif release_id == "ambient-awareness":
                recorded_runtime = adapter.build_and_install_ambient(
                    exported_root=exported_root,
                    home=resolved_home,
                    commit_sha=commit_sha,
                    backup_dir=backup_dir,
                    previous_runtime=prev_runtime,
                )
            elif release_id == "shared-assets":
                cron_specs = spec.get("cron_jobs", [])
                recorded_crons = cron.update_and_verify_jobs(cron_specs, rendered_prompts)
                userbot_kick = adapter.kick_userbot_if_loaded(home=resolved_home)
                recorded_runtime = {"userbot_kick": userbot_kick}
            elif release_id == "bamberg-edition":
                cron_specs = spec.get("cron_jobs", [])
                recorded_crons = cron.update_and_verify_jobs(cron_specs, rendered_prompts)

            # ---- Stage 3: Strict verification before recording success ----
            stage = "verify"
            file_failures: list[str] = []
            for item in prepared_files:
                dest_path = resolved_home / item["target"]
                if not dest_path.is_file():
                    file_failures.append(f"missing after install: {item['target']}")
                    continue
                actual_sha = sha256_file(dest_path)
                if actual_sha != item["expected_sha256"]:
                    file_failures.append(f"SHA-256 mismatch after install: {item['target']}")
                    continue
                actual_exec = bool(stat.S_IMODE(dest_path.stat().st_mode) & 0o111)
                expected_exec = bool(item["mode_int"] & 0o111)
                if actual_exec != expected_exec:
                    file_failures.append(f"executable mode mismatch after install: {item['target']}")
            if file_failures:
                raise VerificationError("file verification failed: " + "; ".join(file_failures))

            verification = {
                "files_verified": len(prepared_files),
                "obsolete_removed": removed_obsolete,
                "leftovers_pruned": pruned_leftovers,
                "cron_jobs_verified": len(recorded_crons),
            }

            if release_id == "shared-assets":
                expected_renderer_sha = sha256_bytes((exported_root / SHARED_RENDERER_SOURCE).read_bytes())
                copy_shas: dict[str, str] = {}
                for target_rel in SHARED_RENDERER_TARGETS:
                    dest_path = resolved_home / target_rel
                    if not dest_path.is_file():
                        raise VerificationError(f"shared renderer copy missing: {target_rel}")
                    actual = sha256_file(dest_path)
                    if actual != expected_renderer_sha:
                        raise VerificationError(f"shared renderer copy mismatch at {target_rel}")
                    copy_shas[target_rel] = actual
                if len(set(copy_shas.values())) != 1:
                    raise VerificationError("Butler and Bamberg copies of news_video.py are not identical")
                verification["renderer_copies"] = {
                    "source": SHARED_RENDERER_SOURCE,
                    "sha256": expected_renderer_sha,
                    "verified_targets": list(SHARED_RENDERER_TARGETS),
                    "copies_identical": True,
                }

            elif release_id == "bamberg-edition":
                expected_edition = json.loads((exported_root / "implementation/bamberg-news/edition.json").read_text(encoding="utf-8"))
                verification["edition"] = adapter.verify_bamberg_edition(home=resolved_home, expected_edition=expected_edition)

            elif release_id == "butler-core":
                if recorded_runtime.get("running_commit") != commit_sha:
                    raise VerificationError(
                        f"butler-core running commit {recorded_runtime.get('running_commit')!r} != {commit_sha!r}"
                    )
                if recorded_runtime.get("policy_config_auto_activated") is not False:
                    raise VerificationError("policy config must not be auto-activated during deployment")
                verification["daemon_commit"] = recorded_runtime.get("running_commit")
                verification["daemon_version"] = recorded_runtime.get("running_version")
                verification["policy_config_auto_activated"] = False

            elif release_id == "ambient-awareness":
                if recorded_runtime.get("running_commit") != commit_sha:
                    raise VerificationError(
                        f"ambient-awareness running commit {recorded_runtime.get('running_commit')!r} != {commit_sha!r}"
                    )
                if recorded_runtime.get("ui_app_commit") != commit_sha:
                    raise VerificationError(
                        f"Butler.app Info.plist commit {recorded_runtime.get('ui_app_commit')!r} != {commit_sha!r}"
                    )
                verification["daemon_commit"] = recorded_runtime.get("running_commit")
                verification["daemon_version"] = recorded_runtime.get("running_version")
                verification["ui_app_commit"] = recorded_runtime.get("ui_app_commit")
                verification["ui_binary_sha256"] = recorded_runtime.get("ui_binary_sha256")

            # ONLY mark verified after every single install, activation, and verification check succeeded!
            return mark_verified(
                resolved_state,
                release_id,
                record,
                commit=commit_sha,
                assets=recorded_assets,
                cron_jobs=recorded_crons,
                runtime=recorded_runtime,
                verification=verification,
            )

        except BaseException as exc:
            mark_incomplete(
                resolved_state,
                release_id,
                record,
                error=f"{type(exc).__name__}: {exc}",
                stage=stage,
                installed_targets=installed_targets,
            )
            raise
        finally:
            if installed_signal_handlers:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)
