"""Ownership manifest loading and strict validation for the four production releases."""
from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path
from typing import Any

from . import RELEASE_IDS
from .templates import find_placeholders

SHARED_RENDERER_SOURCE = "implementation/news-video/lib/news_video.py"
SHARED_RENDERER_TARGETS = (
    ".openclaw/workspace-butler/lib/news_video.py",
    ".openclaw/workspace-bamberg-news/lib/news_video.py",
)

VALID_ASSET_KINDS = frozenset({"file", "built", "generated"})
VALID_SCAN_MODES = frozenset({"strict", "code", "prompts_and_backups"})
_MODE_RE = re.compile(r"^0[0-7]{3}$")

# Paths that must NEVER be managed as overwritten deployment assets.
FORBIDDEN_MANAGED_PATTERNS = (
    ".openclaw/openclaw.json",
    ".openclaw/.env",
    ".openclaw/workspace-butler/USER.md",
    ".openclaw/workspace-butler/LESSONS.md",
    ".openclaw/workspace-butler/config/ai-settings.json",
    ".openclaw/workspace-butler/state/ingest-sources.json",
    ".openclaw/workspace-butler/state/youtube-destination.json",
    ".openclaw/workspace-bamberg-news/state/youtube-destination.json",
    "*/credentials/*",
    "*/runs/*",
    "*/logs/*",
    "*/memory/*",
    "*/backups/*",
    "*.sqlite3",
    "*.sqlite3-*",
    "*.db",
)


class ManifestError(ValueError):
    """Raised when the deployment ownership manifest violates invariants."""


def default_manifest_path() -> Path:
    return Path(__file__).resolve().parents[1] / "manifest.json"


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    target = default_manifest_path() if path is None else Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManifestError(f"cannot load manifest {target}: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"manifest {target} must be a JSON object")
    return data


def load_manifest_for_root(root: Path, fallback_path: Path | None = None) -> dict[str, Any]:
    candidate = Path(root) / "implementation/deploy/manifest.json"
    if candidate.is_file():
        return load_manifest(candidate)
    return load_manifest(fallback_path)


def parse_mode(mode_text: str) -> int:
    if not isinstance(mode_text, str) or not _MODE_RE.fullmatch(mode_text):
        raise ManifestError(f"invalid octal mode: {mode_text!r}")
    return int(mode_text, 8)


def _is_safe_rel_path(value: object) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        return False
    parts = value.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _matches_any(rel_path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    for pattern in patterns:
        norm = pattern.rstrip("/")
        if rel_path == norm or rel_path.startswith(norm + "/"):
            return True
        if fnmatch.fnmatchcase(rel_path, pattern):
            return True
    return False


def release_spec(manifest: dict[str, Any], release_id: str) -> dict[str, Any]:
    releases = manifest.get("releases")
    if not isinstance(releases, dict) or release_id not in releases:
        raise ManifestError(f"unknown release {release_id!r}; expected one of {', '.join(RELEASE_IDS)}")
    spec = releases[release_id]
    if not isinstance(spec, dict):
        raise ManifestError(f"release {release_id!r} specification must be an object")
    return spec


def all_owned_targets(manifest: dict[str, Any]) -> dict[str, str]:
    owned: dict[str, str] = {}
    releases = manifest.get("releases", {})
    if not isinstance(releases, dict):
        return owned
    for release_id, spec in releases.items():
        if not isinstance(spec, dict):
            continue
        for asset in spec.get("assets", []):
            if isinstance(asset, dict) and isinstance(asset.get("target"), str):
                owned[asset["target"]] = release_id
    return owned


def all_preserved_patterns(manifest: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    releases = manifest.get("releases", {})
    if isinstance(releases, dict):
        for spec in releases.values():
            if not isinstance(spec, dict):
                continue
            for item in spec.get("preserved_private_paths", []):
                if isinstance(item, str) and item not in seen:
                    seen.append(item)
    return seen


def path_is_preserved(rel_path: str, preserved_patterns: list[str] | tuple[str, ...]) -> bool:
    return _matches_any(rel_path, preserved_patterns)


def collect_manifest_errors(
    manifest: dict[str, Any],
    repo_root: Path | None = None,
    *,
    check_sources: bool = True,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest root must be a JSON object"]
    if manifest.get("schema_version") != 1:
        errors.append(f"schema_version must be 1, got {manifest.get('schema_version')!r}")
    if manifest.get("deployment_order") != list(RELEASE_IDS):
        errors.append(f"deployment_order must equal {list(RELEASE_IDS)!r}")

    releases = manifest.get("releases")
    if not isinstance(releases, dict):
        errors.append("releases must be a JSON object")
        return errors
    if set(releases.keys()) != set(RELEASE_IDS):
        errors.append(f"releases must be exactly {sorted(RELEASE_IDS)}, got {sorted(releases.keys())}")

    seen_targets: dict[str, str] = {}
    seen_crons: dict[tuple[str, str], str] = {}
    release_file_assets: dict[str, dict[str, dict[str, Any]]] = {}

    for release_id in RELEASE_IDS:
        spec = releases.get(release_id)
        if not isinstance(spec, dict):
            errors.append(f"release {release_id!r} missing or not an object")
            continue

        expected_cmd = f"implementation/deploy/bin/deploy-{release_id}"
        if spec.get("command") != expected_cmd:
            errors.append(f"release {release_id!r} command must be {expected_cmd!r}, got {spec.get('command')!r}")

        assets = spec.get("assets")
        if not isinstance(assets, list) or not assets:
            errors.append(f"release {release_id!r} must define a non-empty assets list")
            continue

        file_map: dict[str, dict[str, Any]] = {}
        release_file_assets[release_id] = file_map

        for idx, asset in enumerate(assets):
            ctx = f"{release_id}.assets[{idx}]"
            if not isinstance(asset, dict):
                errors.append(f"{ctx} must be an object")
                continue
            target = asset.get("target")
            kind = asset.get("kind")
            source = asset.get("source")
            mode = asset.get("mode")
            is_template = asset.get("template")

            if not _is_safe_rel_path(target):
                errors.append(f"{ctx}: invalid target path {target!r}")
                continue
            if kind not in VALID_ASSET_KINDS:
                errors.append(f"{ctx} ({target}): invalid kind {kind!r}")
            if not isinstance(mode, str) or not _MODE_RE.fullmatch(mode):
                errors.append(f"{ctx} ({target}): invalid mode {mode!r}")
            if type(is_template) is not bool:
                errors.append(f"{ctx} ({target}): template must be boolean")

            if target in seen_targets:
                errors.append(f"duplicate ownership of target {target!r}: {seen_targets[target]} and {release_id}")
            else:
                seen_targets[target] = release_id

            if _matches_any(target, FORBIDDEN_MANAGED_PATTERNS):
                errors.append(f"{ctx}: target {target!r} is a private/runtime path and must not be managed")

            if kind == "file":
                if not _is_safe_rel_path(source):
                    errors.append(f"{ctx} ({target}): file asset requires a valid repo source path, got {source!r}")
                else:
                    file_map[target] = asset
                    if repo_root is not None and check_sources:
                        src_path = Path(repo_root) / source
                        if not src_path.is_file():
                            errors.append(f"{ctx} ({target}): source file missing in repo: {source}")
                        else:
                            detected = bool(find_placeholders(src_path.read_bytes()))
                            if detected != is_template:
                                errors.append(
                                    f"{ctx} ({target}): template={is_template} disagrees with source {source} "
                                    f"(placeholders detected={detected})"
                                )
            elif source is not None:
                if not _is_safe_rel_path(source):
                    errors.append(f"{ctx} ({target}): invalid source path {source!r}")
                elif repo_root is not None and check_sources:
                    src_path = Path(repo_root) / source
                    if not src_path.exists():
                        errors.append(f"{ctx} ({target}): source path missing in repo: {source}")

        managed_dirs = spec.get("managed_dirs", [])
        if not isinstance(managed_dirs, list):
            errors.append(f"{release_id}.managed_dirs must be a list")
        else:
            for idx, entry in enumerate(managed_dirs):
                if isinstance(entry, str):
                    if not _is_safe_rel_path(entry):
                        errors.append(f"{release_id}.managed_dirs[{idx}]: invalid path {entry!r}")
                elif isinstance(entry, dict):
                    if not _is_safe_rel_path(entry.get("path")):
                        errors.append(f"{release_id}.managed_dirs[{idx}]: invalid path {entry.get('path')!r}")
                    if entry.get("scan_mode") not in VALID_SCAN_MODES:
                        errors.append(f"{release_id}.managed_dirs[{idx}]: invalid scan_mode {entry.get('scan_mode')!r}")
                else:
                    errors.append(f"{release_id}.managed_dirs[{idx}]: must be string or object")

        cron_jobs = spec.get("cron_jobs", [])
        if not isinstance(cron_jobs, list):
            errors.append(f"{release_id}.cron_jobs must be a list")
            continue
        for idx, job in enumerate(cron_jobs):
            ctx = f"{release_id}.cron_jobs[{idx}]"
            if not isinstance(job, dict):
                errors.append(f"{ctx} must be an object")
                continue
            agent_id = job.get("agent_id")
            name = job.get("name")
            prompt_target = job.get("prompt_target")
            prompt_source = job.get("prompt_source")
            is_template = job.get("template")
            if not isinstance(agent_id, str) or not agent_id.strip():
                errors.append(f"{ctx}: invalid agent_id {agent_id!r}")
                continue
            if not isinstance(name, str) or not name.strip():
                errors.append(f"{ctx}: invalid name {name!r}")
                continue
            key = (agent_id, name)
            if key in seen_crons:
                errors.append(f"duplicate ownership of cron job {agent_id}/{name}: {seen_crons[key]} and {release_id}")
            else:
                seen_crons[key] = release_id

            if prompt_target not in file_map:
                errors.append(
                    f"{ctx} ({agent_id}/{name}): prompt_target {prompt_target!r} is not owned as a file asset by {release_id}"
                )
            else:
                asset = file_map[prompt_target]
                if asset.get("source") != prompt_source:
                    errors.append(
                        f"{ctx} ({agent_id}/{name}): prompt_source {prompt_source!r} differs from asset source {asset.get('source')!r}"
                    )
                if asset.get("template") != is_template:
                    errors.append(
                        f"{ctx} ({agent_id}/{name}): template={is_template!r} differs from asset template={asset.get('template')!r}"
                    )

    # Dual news_video.py renderer copy invariant
    shared_files = release_file_assets.get("shared-assets", {})
    for renderer_target in SHARED_RENDERER_TARGETS:
        asset = shared_files.get(renderer_target)
        if asset is None:
            errors.append(f"shared-assets must own renderer copy {renderer_target!r}")
        elif asset.get("source") != SHARED_RENDERER_SOURCE:
            errors.append(
                f"shared-assets renderer copy {renderer_target!r} must use source {SHARED_RENDERER_SOURCE!r}, "
                f"got {asset.get('source')!r}"
            )

    return errors


def validate_manifest(
    manifest: dict[str, Any],
    repo_root: Path | None = None,
    *,
    check_sources: bool = True,
) -> dict[str, Any]:
    errors = collect_manifest_errors(manifest, repo_root=repo_root, check_sources=check_sources)
    if errors:
        raise ManifestError("invalid deployment manifest:\n- " + "\n- ".join(errors))
    return manifest
