"""Strictly read-only drift detection against the recorded deployment commit and a repo compare ref."""
from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any, Mapping

from .git_source import diff_names, is_ancestor, read_file_at_commit, read_files_at_commit, resolve_commit
from .manifest import (
    SHARED_RENDERER_SOURCE,
    SHARED_RENDERER_TARGETS,
    all_owned_targets,
    all_preserved_patterns,
    load_manifest,
    parse_mode,
    path_is_preserved,
    release_spec,
)
from .openclaw_cron import OpenClawCronClient
from .runtime_adapters import SystemRuntimeAdapter
from .state import load_record, sha256_bytes, sha256_file
from .templates import TemplateResolutionError, render_bytes, resolve_host_values

_CODE_SUFFIXES = frozenset({".py", ".js", ".mjs", ".cjs", ".sh", ".zsh", ".yaml", ".yml", ".json", ".plist"})
_BACKUP_MARKERS = (".bak", ".pre-", ".orig", ".old", ".tmp", ".before-", ".release")


def _looks_like_backup(filename: str) -> bool:
    return any(marker in filename for marker in _BACKUP_MARKERS) or filename.endswith("~")


def _is_leftover_candidate(path: Path, filename: str, scan_mode: str) -> bool:
    if filename in (".DS_Store",) or filename.startswith("."):
        return False
    if scan_mode == "strict":
        return True
    if scan_mode == "code":
        if _looks_like_backup(filename):
            return True
        if path.suffix in _CODE_SUFFIXES:
            return True
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
            if bool(mode & 0o111):
                return True
        except OSError:
            pass
        return False
    if scan_mode == "prompts_and_backups":
        if _looks_like_backup(filename):
            return True
        if filename.endswith("-cron-prompt.txt") or filename.endswith("-worker-prompt.txt"):
            return True
        return False
    return False


def _load_manifest_at_commit(repo_root: Path, commit_sha: str | None) -> dict[str, Any]:
    if commit_sha:
        raw = read_file_at_commit(repo_root, commit_sha, "implementation/deploy/manifest.json")
        if raw is not None:
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    return parsed
            except (UnicodeDecodeError, ValueError):
                pass
    return load_manifest()


def _compare_repo_changes(
    *,
    repo_root: Path,
    release_id: str,
    recorded_commit: str | None,
    compare_ref: str,
    recorded_manifest: dict[str, Any],
) -> dict[str, Any]:
    compare_sha = resolve_commit(repo_root, compare_ref)
    if not recorded_commit:
        return {
            "ref": compare_ref,
            "commit": compare_sha,
            "recorded_commit": None,
            "matches_recorded": False,
            "newer_than_recorded": True,
            "changed_in_repo": [],
        }

    if compare_sha == recorded_commit:
        return {
            "ref": compare_ref,
            "commit": compare_sha,
            "recorded_commit": recorded_commit,
            "matches_recorded": True,
            "newer_than_recorded": False,
            "changed_in_repo": [],
        }

    compare_manifest = _load_manifest_at_commit(repo_root, compare_sha)
    watched_sources: set[str] = set()
    watched_prefixes: list[str] = []
    for manifest in (recorded_manifest, compare_manifest):
        try:
            spec = release_spec(manifest, release_id)
        except Exception:
            continue
        for asset in spec.get("assets", []):
            src = asset.get("source")
            if isinstance(src, str) and src:
                watched_sources.add(src)
        for prefix in spec.get("repo_watch_prefixes", []):
            if isinstance(prefix, str) and prefix and prefix not in watched_prefixes:
                watched_prefixes.append(prefix)

    all_changed = diff_names(repo_root, recorded_commit, compare_sha)
    relevant: list[str] = []
    for path in all_changed:
        if path in watched_sources or any(path == p or path.startswith(p.rstrip("/") + "/") for p in watched_prefixes):
            relevant.append(path)
        elif path == "implementation/deploy/manifest.json":
            rec_section = recorded_manifest.get("releases", {}).get(release_id)
            cmp_section = compare_manifest.get("releases", {}).get(release_id)
            if rec_section != cmp_section:
                relevant.append(path)

    return {
        "ref": compare_ref,
        "commit": compare_sha,
        "recorded_commit": recorded_commit,
        "matches_recorded": False,
        "newer_than_recorded": is_ancestor(repo_root, recorded_commit, compare_sha),
        "changed_in_repo": relevant,
    }


def _check_runtime_drift(
    release_id: str,
    *,
    home: Path,
    recorded_commit: str,
    record: dict[str, Any],
    runtime_adapter: SystemRuntimeAdapter,
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    recorded_runtime = record.get("runtime") if isinstance(record.get("runtime"), dict) else {}

    if release_id == "butler-core":
        probe = runtime_adapter.probe_core_runtime(home=home)
        if not probe.get("daemon_reachable"):
            issues.append({"component": "butler-core-daemon", "reason": "unreachable", "detail": probe.get("daemon_error")})
        else:
            if probe.get("running_commit") != recorded_commit:
                issues.append({
                    "component": "butler-core-daemon",
                    "reason": "commit_mismatch",
                    "expected_commit": recorded_commit,
                    "actual_commit": probe.get("running_commit"),
                })
            expected_ver = recorded_runtime.get("version")
            if expected_ver and probe.get("running_version") != expected_ver:
                issues.append({
                    "component": "butler-core-daemon",
                    "reason": "version_mismatch",
                    "expected_version": expected_ver,
                    "actual_version": probe.get("running_version"),
                })
        if probe.get("venv_commit") != recorded_commit:
            issues.append({
                "component": "butler-core-venv",
                "reason": "commit_mismatch",
                "expected_commit": recorded_commit,
                "actual_commit": probe.get("venv_commit"),
            })
        for key, label in (
            ("launcher_app_exists", ".openclaw/tools/butler-core/ButlerCore.app"),
            ("runtime_cli_exists", ".openclaw/tools/butler-core/bin/butler-core"),
            ("workspace_cli_exists", ".openclaw/workspace-butler/bin/butler-core"),
            ("launch_agent_exists", "Library/LaunchAgents/com.boris.butler-core.plist"),
            ("runtime_config_exists", ".local/share/butler-core/runtime.json"),
        ):
            if not probe.get(key):
                issues.append({"component": label, "reason": "missing"})

    elif release_id == "ambient-awareness":
        probe = runtime_adapter.probe_ambient_runtime(home=home)
        if not probe.get("daemon_reachable"):
            issues.append({"component": "ambient-awareness-daemon", "reason": "unreachable", "detail": probe.get("daemon_error")})
        else:
            if probe.get("running_commit") != recorded_commit:
                issues.append({
                    "component": "ambient-awareness-daemon",
                    "reason": "commit_mismatch",
                    "expected_commit": recorded_commit,
                    "actual_commit": probe.get("running_commit"),
                })
            expected_ver = recorded_runtime.get("version")
            if expected_ver and probe.get("running_version") != expected_ver:
                issues.append({
                    "component": "ambient-awareness-daemon",
                    "reason": "version_mismatch",
                    "expected_version": expected_ver,
                    "actual_version": probe.get("running_version"),
                })
        if probe.get("venv_ambient_commit") != recorded_commit:
            issues.append({
                "component": "ambient-venv-butler_ambient",
                "reason": "commit_mismatch",
                "expected_commit": recorded_commit,
                "actual_commit": probe.get("venv_ambient_commit"),
            })
        if probe.get("venv_core_commit") != recorded_commit:
            issues.append({
                "component": "ambient-venv-butler_core",
                "reason": "commit_mismatch",
                "expected_commit": recorded_commit,
                "actual_commit": probe.get("venv_core_commit"),
            })
        ui_app = probe.get("ui_app") or {}
        if not ui_app.get("exists"):
            issues.append({"component": "Applications/Butler.app", "reason": "missing"})
        else:
            if ui_app.get("commit") != recorded_commit:
                issues.append({
                    "component": "Applications/Butler.app",
                    "reason": "commit_mismatch",
                    "expected_commit": recorded_commit,
                    "actual_commit": ui_app.get("commit"),
                })
            expected_ui_sha = recorded_runtime.get("ui_binary_sha256")
            if expected_ui_sha and ui_app.get("binary_sha256") != expected_ui_sha:
                issues.append({
                    "component": "Applications/Butler.app/Contents/MacOS/Butler",
                    "reason": "binary_sha_mismatch",
                    "expected_sha256": expected_ui_sha,
                    "actual_sha256": ui_app.get("binary_sha256"),
                })
        expected_helpers = recorded_runtime.get("native_helpers_sha256") or {}
        live_helpers = probe.get("native_helpers_sha256") or {}
        for helper, expected_sha in expected_helpers.items():
            actual_sha = live_helpers.get(helper)
            if actual_sha is None:
                issues.append({"component": f".openclaw/tools/ambient-awareness/native/{helper}", "reason": "missing"})
            elif actual_sha != expected_sha:
                issues.append({
                    "component": f".openclaw/tools/ambient-awareness/native/{helper}",
                    "reason": "binary_sha_mismatch",
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                })
        for key, label in (
            ("libspeexdsp_exists", ".openclaw/tools/ambient-awareness/native/libspeexdsp.1.dylib"),
            ("launcher_app_exists", ".openclaw/tools/ambient-awareness/ButlerAwareness.app"),
            ("runtime_cli_exists", ".openclaw/tools/ambient-awareness/bin/butler-ambient"),
            ("workspace_cli_exists", ".openclaw/workspace-butler/bin/butler-ambient"),
            ("mcporter_entry_ok", ".openclaw/workspace-butler/config/mcporter.json"),
            ("launch_agent_exists", "Library/LaunchAgents/com.boris.butler-awareness.plist"),
        ):
            if not probe.get(key):
                issues.append({"component": label, "reason": "missing_or_mismatched"})

    return issues


def check_drift(
    release_id: str,
    *,
    repo_root: Path,
    home: Path,
    state_dir: Path,
    compare_ref: str = "HEAD",
    env: Mapping[str, str] | None = None,
    cron_client: OpenClawCronClient | None = None,
    runtime_adapter: SystemRuntimeAdapter | None = None,
) -> dict[str, Any]:
    """Strictly read-only drift evaluation comparing live installation against its recorded commit."""
    resolved_home = Path(home).expanduser().resolve()
    resolved_repo = Path(repo_root).expanduser().resolve()
    resolved_state = Path(state_dir).expanduser().resolve()

    record = load_record(resolved_state, release_id)
    if record is None:
        current_manifest = load_manifest()
        spec = release_spec(current_manifest, release_id)
        repo_cmp = _compare_repo_changes(
            repo_root=resolved_repo,
            release_id=release_id,
            recorded_commit=None,
            compare_ref=compare_ref,
            recorded_manifest=current_manifest,
        )
        return {
            "release": release_id,
            "installed": False,
            "status": "uninstalled",
            "verified": False,
            "deployment_incomplete": False,
            "has_local_drift": True,
            "has_repo_updates": True,
            "recorded_commit": None,
            "changed": [],
            "missing": [asset["target"] for asset in spec.get("assets", [])],
            "leftover": [],
            "renderer_copies": None,
            "cron_drift": {"checked": len(spec.get("cron_jobs", [])), "missing_jobs": [], "message_mismatches": [], "error": None},
            "runtime_drift": [],
            "repo_comparison": repo_cmp,
        }

    is_verified = record.get("status") == "verified" and record.get("verified") is True
    deployment_incomplete = not is_verified
    recorded_commit = (
        record.get("commit") if is_verified else (record.get("attempt_commit") or record.get("previous_verified_commit"))
    )

    manifest = _load_manifest_at_commit(resolved_repo, recorded_commit)
    spec = release_spec(manifest, release_id)
    host_values = resolve_host_values(resolved_home, env=env)

    changed: list[dict[str, Any]] = []
    missing: list[str] = []
    expected_prompts: dict[str, str] = {}
    renderer_expected_sha: str | None = None
    renderer_entries: dict[str, dict[str, Any]] = {}

    file_assets = [asset for asset in spec.get("assets", []) if asset.get("kind") == "file"]
    current_release_targets = {asset["target"] for asset in spec.get("assets", [])}
    all_owned = set(all_owned_targets(manifest).keys())
    preserved = all_preserved_patterns(manifest)

    source_blobs: dict[str, bytes | None] = (
        read_files_at_commit(resolved_repo, recorded_commit, [asset["source"] for asset in file_assets])
        if recorded_commit and file_assets
        else {}
    )

    for asset in file_assets:
        target_rel = asset["target"]
        source_rel = asset["source"]
        is_template = bool(asset.get("template"))
        expected_mode = parse_mode(asset["mode"])
        expected_exec = bool(expected_mode & 0o111)

        raw = source_blobs.get(source_rel) if recorded_commit else None
        if raw is None:
            changed.append({
                "target": target_rel,
                "reason": "source_missing_in_commit",
                "source": source_rel,
                "commit": recorded_commit,
            })
            continue
        try:
            expected_bytes = render_bytes(raw, is_template=is_template, values=host_values, label=source_rel)
        except TemplateResolutionError as exc:
            changed.append({"target": target_rel, "reason": "template_resolution_error", "error": str(exc)})
            continue

        expected_sha = sha256_bytes(expected_bytes)
        expected_prompts[target_rel] = expected_bytes.decode("utf-8", errors="replace")

        if release_id == "shared-assets" and target_rel in SHARED_RENDERER_TARGETS:
            renderer_expected_sha = expected_sha

        live_path = resolved_home / target_rel
        if not live_path.is_file():
            missing.append(target_rel)
            if release_id == "shared-assets" and target_rel in SHARED_RENDERER_TARGETS:
                renderer_entries[target_rel] = {
                    "status": "missing",
                    "actual_sha256": None,
                    "matches_commit": False,
                }
            continue

        actual_sha = sha256_file(live_path)
        actual_mode = stat.S_IMODE(live_path.stat().st_mode)
        actual_exec = bool(actual_mode & 0o111)

        if release_id == "shared-assets" and target_rel in SHARED_RENDERER_TARGETS:
            matches = actual_sha == expected_sha
            renderer_entries[target_rel] = {
                "status": "ok" if matches else "changed",
                "actual_sha256": actual_sha,
                "matches_commit": matches,
            }

        if actual_sha != expected_sha:
            changed.append({
                "target": target_rel,
                "reason": "content_mismatch",
                "expected_sha256": expected_sha,
                "actual_sha256": actual_sha,
            })
        elif actual_exec != expected_exec:
            changed.append({
                "target": target_rel,
                "reason": "mode_mismatch",
                "expected_mode": asset["mode"],
                "actual_mode": f"0{actual_mode:03o}",
            })

    # Independent renderer copy summary for shared-assets.
    renderer_copies: dict[str, Any] | None = None
    if release_id == "shared-assets":
        shas = [renderer_entries.get(t, {}).get("actual_sha256") for t in SHARED_RENDERER_TARGETS]
        copies_identical = all(s is not None for s in shas) and len(set(shas)) == 1
        renderer_copies = {
            "source": SHARED_RENDERER_SOURCE,
            "expected_sha256": renderer_expected_sha,
            "copies": {t: renderer_entries.get(t, {"status": "missing", "actual_sha256": None, "matches_commit": False}) for t in SHARED_RENDERER_TARGETS},
            "copies_identical": copies_identical,
        }

    # Leftover detection: (a) obsolete previously tracked assets still on disk; (b) stray files in managed_dirs.
    leftover: list[dict[str, Any]] = []
    seen_leftovers: set[str] = set()

    prev_assets = record.get("previous_verified_assets") or {}
    if isinstance(prev_assets, dict):
        for prev_target in sorted(prev_assets.keys()):
            if prev_target in current_release_targets or prev_target in all_owned or path_is_preserved(prev_target, preserved):
                continue
            if (resolved_home / prev_target).exists():
                seen_leftovers.add(prev_target)
                leftover.append({"target": prev_target, "reason": "removed_from_manifest"})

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
            if rel in all_owned or rel in seen_leftovers or path_is_preserved(rel, preserved):
                continue
            if _is_leftover_candidate(child, child.name, scan_mode):
                seen_leftovers.add(rel)
                leftover.append({"target": rel, "reason": f"unmanaged_in_{scan_mode}_dir"})

    # Read-only OpenClaw cron verification.
    cron_specs = spec.get("cron_jobs", [])
    if cron_specs:
        client = cron_client or OpenClawCronClient(home=resolved_home, env=env)
        cron_drift = client.check_jobs_drift(cron_specs, expected_prompts)
    else:
        cron_drift = {"checked": 0, "missing_jobs": [], "message_mismatches": [], "error": None}

    # Read-only runtime verification for daemon releases.
    adapter = runtime_adapter or SystemRuntimeAdapter(env=env)
    runtime_drift = (
        _check_runtime_drift(release_id, home=resolved_home, recorded_commit=recorded_commit, record=record, runtime_adapter=adapter)
        if recorded_commit
        else []
    )

    # Repository comparison against --compare-ref (separate from local drift!).
    repo_comparison = _compare_repo_changes(
        repo_root=resolved_repo,
        release_id=release_id,
        recorded_commit=recorded_commit,
        compare_ref=compare_ref,
        recorded_manifest=manifest,
    )

    has_cron_drift = bool(cron_drift.get("missing_jobs") or cron_drift.get("message_mismatches") or cron_drift.get("error"))
    has_local_drift = bool(deployment_incomplete or changed or missing or leftover or has_cron_drift or runtime_drift)
    has_repo_updates = bool((not repo_comparison["matches_recorded"]) and repo_comparison["changed_in_repo"])

    if deployment_incomplete:
        status = "incomplete"
    elif has_local_drift:
        status = "drifted"
    else:
        status = "clean"

    return {
        "release": release_id,
        "installed": True,
        "status": status,
        "verified": is_verified,
        "deployment_incomplete": deployment_incomplete,
        "incomplete_error": record.get("error") if deployment_incomplete else None,
        "has_local_drift": has_local_drift,
        "has_repo_updates": has_repo_updates,
        "recorded_commit": recorded_commit,
        "changed": changed,
        "missing": missing,
        "leftover": leftover,
        "renderer_copies": renderer_copies,
        "cron_drift": cron_drift,
        "runtime_drift": runtime_drift,
        "repo_comparison": repo_comparison,
    }
