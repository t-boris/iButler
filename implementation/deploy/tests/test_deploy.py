"""Comprehensive unit and integration tests for the four-command deployment & drift framework.

All tests run strictly in isolated temporary directories and temporary Git repositories.
They NEVER read or modify the real host HOME or ~/.openclaw/.
"""
from __future__ import annotations

import copy
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

DEPLOY_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = DEPLOY_ROOT.parents[1]
if str(DEPLOY_ROOT) not in sys.path:
    sys.path.insert(0, str(DEPLOY_ROOT))

from butler_deploy import RELEASE_IDS
from butler_deploy.engine import AuthorizationError, VerificationError, deploy_release, get_status, run_drift
from butler_deploy.manifest import (
    SHARED_RENDERER_SOURCE,
    SHARED_RENDERER_TARGETS,
    collect_manifest_errors,
    load_manifest,
    validate_manifest,
)
from butler_deploy.openclaw_cron import OpenClawCronClient, OpenClawCronError, extract_json_payload
from butler_deploy.runtime_adapters import (
    AMBIENT_NATIVE_HELPERS,
    RuntimeAdapterError,
    SystemRuntimeAdapter,
    UI_BUNDLE_ID,
)
from butler_deploy.state import atomic_write_bytes, atomic_write_json, load_record, sha256_bytes, sha256_file
from butler_deploy.templates import TemplateResolutionError


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test Author",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test Committer",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        },
    )
    return done.stdout.strip()


def _create_isolated_repo_snapshot(dest_repo: Path) -> str:
    """Copy all manifest-referenced source files + manifest into a fresh local Git repo and commit."""
    manifest = load_manifest(DEPLOY_ROOT / "manifest.json")
    needed_files: set[str] = {
        "implementation/deploy/manifest.json",
        "implementation/butler-core/butler_core/__init__.py",
        "implementation/butler-core/native/launcher.swift",
        "implementation/ambient-awareness/butler_ambient/__init__.py",
        "implementation/ambient-awareness/butler_ambient/native/launcher.swift",
        "implementation/ambient-awareness/build_app.py",
        "implementation/ambient-awareness/dialogue_server.py",
    }
    for spec in manifest["releases"].values():
        for asset in spec["assets"]:
            src = asset.get("source")
            if isinstance(src, str) and (REPO_ROOT / src).is_file():
                needed_files.add(src)

    for rel in sorted(needed_files):
        src = REPO_ROOT / rel
        dst = dest_repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    _git(dest_repo, "init", "-b", "main")
    _git(dest_repo, "add", ".")
    _git(dest_repo, "commit", "-m", "initial snapshot")
    return _git(dest_repo, "rev-parse", "HEAD")


def _make_fake_cron_jobs(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    idx = 1
    for release_id in ("shared-assets", "bamberg-edition"):
        for spec in manifest["releases"][release_id]["cron_jobs"]:
            jobs.append({
                "id": f"job-{idx:03d}-{spec['name']}",
                "agentId": spec["agent_id"],
                "name": spec["name"],
                "enabled": True,
                "schedule": {"kind": "cron", "expr": f"{idx % 60} 5 * * *", "tz": "America/Chicago" if spec["agent_id"] == "butler" else "Europe/Berlin"},
                "delivery": {"mode": "none"},
                "payload": {"kind": "agentTurn", "message": f"initial prompt for {spec['name']}"},
            })
            idx += 1
    return jobs


class FakeOpenClawCronClient(OpenClawCronClient):
    """In-memory OpenClaw cron double supporting exact edit/read-back and fault injection."""

    def __init__(self, jobs: list[dict[str, Any]], *, home: Path) -> None:
        super().__init__(home=home, env={"HOME": str(home)})
        self.jobs: list[dict[str, Any]] = copy.deepcopy(jobs)
        self.edit_calls: list[tuple[str, str]] = []
        self.corrupt_edit_for: set[str] = set()
        self.mutate_schedule_for: set[str] = set()
        self.mutate_delivery_for: set[str] = set()

    def list_jobs(self) -> list[dict[str, Any]]:
        from butler_deploy.openclaw_cron import normalize_job
        return [normalize_job(copy.deepcopy(j)) for j in self.jobs]

    def edit_message(self, job_id: str, message: str) -> None:
        self.edit_calls.append((job_id, message))
        for job in self.jobs:
            if job["id"] == job_id:
                if job["name"] in self.corrupt_edit_for:
                    job["payload"]["message"] = message + "\nCORRUPTED_BY_OPENCLAW"
                else:
                    job["payload"]["message"] = message
                if job["name"] in self.mutate_schedule_for:
                    job["schedule"] = {"kind": "cron", "expr": "99 99 * * *", "tz": "UTC"}
                if job["name"] in self.mutate_delivery_for:
                    job["delivery"] = {"mode": "announce", "target": "changed"}
                return
        raise OpenClawCronError(f"job not found: {job_id}")


class FakeRuntimeAdapter(SystemRuntimeAdapter):
    """Injectable runtime adapter for isolated core, ambient, shared, and bamberg tests."""

    def __init__(self, *, env: dict[str, str] | None = None) -> None:
        super().__init__(env=env or {})
        self.core_running_version: str | None = None
        self.core_running_commit: str | None = None
        self.core_active_config: int = 7
        self.core_force_stale_commit: str | None = None
        self.core_force_config_change: bool = False
        self.core_launcher_rebuilds: int = 0

        self.ambient_running_version: str | None = None
        self.ambient_running_commit: str | None = None
        self.ambient_force_stale_commit: str | None = None
        self.ambient_enrollment_stage: str | None = None
        self.ambient_launcher_rebuilds: int = 0
        self.userbot_kicks: int = 0

    def build_and_install_core(
        self,
        *,
        exported_root: Path,
        home: Path,
        commit_sha: str,
        backup_dir: Path,
        previous_runtime: dict[str, Any] | None,
        install_bridge: bool = False,
    ) -> dict[str, Any]:
        core_src = exported_root / "implementation/butler-core"
        expected_version = "0.19.1"
        launcher_sha = sha256_file(core_src / "native/launcher.swift")
        runtime_dir = home / ".openclaw/tools/butler-core"
        state_dir = home / ".local/share/butler-core"
        app_bin = runtime_dir / "ButlerCore.app/Contents/MacOS/ButlerCore"

        prev_launcher_sha = (previous_runtime or {}).get("launcher_source_sha256")
        need_rebuild_app = (not app_bin.is_file()) or (
            isinstance(prev_launcher_sha, str) and prev_launcher_sha != launcher_sha
        )
        if need_rebuild_app:
            self.core_launcher_rebuilds += 1
            atomic_write_bytes(app_bin, b"fake-butler-core-launcher", mode=0o755)

        rel_file = runtime_dir / ".venv/lib/python3.12/site-packages/butler_core/_release.json"
        atomic_write_json(rel_file, {"version": expected_version, "commit": commit_sha}, mode=0o644)
        atomic_write_bytes(runtime_dir / "bin/butler-core", b"#!/bin/sh\necho core\n", mode=0o755)
        atomic_write_bytes(home / ".openclaw/workspace-butler/bin/butler-core", b"#!/bin/sh\necho core\n", mode=0o755)
        atomic_write_bytes(home / "Library/LaunchAgents/com.boris.butler-core.plist", b"<plist/>", mode=0o600)
        atomic_write_json(state_dir / "runtime.json", {"schema": 1, "owner_telegram_id": "777000111"}, mode=0o600)
        atomic_write_json(state_dir / "config-generated.json", {"schema": 1, "staged": True}, mode=0o600)

        pre_cfg = self.core_active_config
        if self.core_force_config_change:
            self.core_active_config += 1
            raise RuntimeAdapterError(
                f"active policy config changed unexpectedly during deploy ({pre_cfg} -> {self.core_active_config})"
            )

        self.core_running_version = expected_version
        self.core_running_commit = self.core_force_stale_commit or commit_sha

        return {
            "version": expected_version,
            "commit": commit_sha,
            "running_version": self.core_running_version,
            "running_commit": self.core_running_commit,
            "active_config": self.core_active_config,
            "policy_config_staged": True,
            "policy_config_auto_activated": False,
            "wheel_name": f"butler_core-{expected_version}-py3-none-any.whl",
            "wheel_sha256": sha256_bytes(commit_sha.encode()),
            "launcher_source_sha256": launcher_sha,
            "launcher_rebuilt": need_rebuild_app,
        }

    def probe_core_runtime(self, *, home: Path) -> dict[str, Any]:
        base = super().probe_core_runtime(home=home)
        base["daemon_reachable"] = self.core_running_commit is not None
        base["daemon_error"] = None if self.core_running_commit is not None else "not running"
        base["running_version"] = self.core_running_version
        base["running_commit"] = self.core_running_commit
        base["active_config"] = self.core_active_config
        return base

    def preflight_ambient(self, *, home: Path) -> None:
        if self.ambient_enrollment_stage in {"authenticating", "recording", "validating"}:
            raise RuntimeAdapterError(f"owner enrollment in progress (stage={self.ambient_enrollment_stage!r}); refusing deployment")

    def build_and_install_ambient(
        self,
        *,
        exported_root: Path,
        home: Path,
        commit_sha: str,
        backup_dir: Path,
        previous_runtime: dict[str, Any] | None,
    ) -> dict[str, Any]:
        self.preflight_ambient(home=home)
        ambient_src = exported_root / "implementation/ambient-awareness"
        expected_version = "0.12.9"
        expected_core_version = "0.19.1"
        launcher_sha = sha256_file(ambient_src / "butler_ambient/native/launcher.swift")

        runtime_dir = home / ".openclaw/tools/ambient-awareness"
        app_bin = runtime_dir / "ButlerAwareness.app/Contents/MacOS/ButlerAwareness"

        prev_launcher_sha = (previous_runtime or {}).get("launcher_source_sha256")
        need_rebuild_app = (not app_bin.is_file()) or (
            isinstance(prev_launcher_sha, str) and prev_launcher_sha != launcher_sha
        )
        if need_rebuild_app:
            self.ambient_launcher_rebuilds += 1
            atomic_write_bytes(app_bin, b"fake-butler-awareness-launcher", mode=0o755)

        site = runtime_dir / ".venv/lib/python3.12/site-packages"
        atomic_write_json(site / "butler_ambient/_release.json", {"version": expected_version, "commit": commit_sha}, mode=0o644)
        atomic_write_json(site / "butler_core/_release.json", {"version": expected_core_version, "commit": commit_sha}, mode=0o644)

        native_hashes: dict[str, str] = {}
        for helper in AMBIENT_NATIVE_HELPERS:
            native_hashes[helper] = atomic_write_bytes(
                runtime_dir / "native" / helper, f"helper:{helper}:{commit_sha}".encode(), mode=0o755
            )
        atomic_write_bytes(runtime_dir / "native/libspeexdsp.1.dylib", b"fake-speexdsp", mode=0o755)

        ui_app = home / "Applications/Butler.app/Contents"
        ui_info = {
            "CFBundleIdentifier": UI_BUNDLE_ID,
            "CFBundleShortVersionString": expected_version,
            "CFBundleVersion": expected_version,
            "ButlerGitCommit": commit_sha,
        }
        atomic_write_bytes(ui_app / "Info.plist", plistlib.dumps(ui_info), mode=0o644)
        ui_bin_sha = atomic_write_bytes(ui_app / "MacOS/Butler", f"ui-bin:{commit_sha}".encode(), mode=0o755)

        cli_cmd = runtime_dir / "bin/butler-ambient"
        atomic_write_bytes(cli_cmd, b"#!/bin/sh\necho ambient\n", mode=0o700)
        atomic_write_bytes(home / ".openclaw/workspace-butler/bin/butler-ambient", b"#!/bin/sh\necho ambient\n", mode=0o700)

        mcporter_path = home / ".openclaw/workspace-butler/config/mcporter.json"
        cfg = json.loads(mcporter_path.read_text(encoding="utf-8")) if mcporter_path.is_file() else {"mcpServers": {}}
        cfg.setdefault("mcpServers", {})["butler-ambient"] = {"command": str(cli_cmd), "args": ["mcp"]}
        atomic_write_json(mcporter_path, cfg, mode=0o600)

        atomic_write_bytes(home / "Library/LaunchAgents/com.boris.butler-awareness.plist", b"<plist/>", mode=0o600)
        atomic_write_bytes(home / "Library/LaunchAgents/com.boris.butler-dialogue-ollama.plist", b"<plist/>", mode=0o600)

        self.ambient_running_version = expected_version
        self.ambient_running_commit = self.ambient_force_stale_commit or commit_sha

        return {
            "version": expected_version,
            "core_version": expected_core_version,
            "commit": commit_sha,
            "running_version": self.ambient_running_version,
            "running_commit": self.ambient_running_commit,
            "launcher_source_sha256": launcher_sha,
            "launcher_rebuilt": need_rebuild_app,
            "ui_app_version": expected_version,
            "ui_app_commit": commit_sha,
            "ui_binary_sha256": ui_bin_sha,
            "native_helpers_sha256": native_hashes,
        }

    def probe_ambient_runtime(self, *, home: Path) -> dict[str, Any]:
        base = super().probe_ambient_runtime(home=home)
        base["daemon_reachable"] = self.ambient_running_commit is not None
        base["daemon_error"] = None if self.ambient_running_commit is not None else "not running"
        base["running_version"] = self.ambient_running_version
        base["running_commit"] = self.ambient_running_commit
        return base

    def kick_userbot_if_loaded(self, *, home: Path) -> dict[str, Any]:
        self.userbot_kicks += 1
        return {"kicked": False, "reason": "fake_adapter"}


class ManifestInvariantsTest(unittest.TestCase):
    def test_repository_manifest_validates_with_zero_errors(self) -> None:
        manifest = load_manifest(DEPLOY_ROOT / "manifest.json")
        validate_manifest(manifest, repo_root=REPO_ROOT, check_sources=True)
        self.assertEqual(manifest["deployment_order"], list(RELEASE_IDS))
        self.assertEqual(set(manifest["releases"].keys()), set(RELEASE_IDS))
        self.assertEqual(len(manifest["releases"]["shared-assets"]["cron_jobs"]), 12)
        self.assertEqual(len(manifest["releases"]["bamberg-edition"]["cron_jobs"]), 2)
        self.assertEqual(len(manifest["releases"]["butler-core"]["cron_jobs"]), 0)
        self.assertEqual(len(manifest["releases"]["ambient-awareness"]["cron_jobs"]), 0)

    def test_exactly_four_executable_commands_exist(self) -> None:
        bin_dir = DEPLOY_ROOT / "bin"
        commands = sorted(p.name for p in bin_dir.iterdir() if p.is_file())
        self.assertEqual(
            commands,
            [
                "deploy-ambient-awareness",
                "deploy-bamberg-edition",
                "deploy-butler-core",
                "deploy-shared-assets",
            ],
        )
        for name in commands:
            path = bin_dir / name
            self.assertTrue(os.access(path, os.X_OK), f"{name} is not executable")
            self.assertTrue(path.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n"))

    def test_validate_manifest_rejects_overlap_private_paths_and_mismatched_crons(self) -> None:
        base = load_manifest(DEPLOY_ROOT / "manifest.json")

        # 1. Duplicate target ownership across two releases.
        dup = copy.deepcopy(base)
        dup["releases"]["bamberg-edition"]["assets"].append({
            "target": ".openclaw/workspace-bamberg-news/lib/news_video.py",
            "source": SHARED_RENDERER_SOURCE,
            "kind": "file",
            "mode": "0644",
            "template": False,
        })
        errors = collect_manifest_errors(dup, repo_root=REPO_ROOT, check_sources=True)
        self.assertTrue(any("duplicate ownership of target" in e for e in errors), errors)

        # 2. Private path listed as managed asset.
        priv = copy.deepcopy(base)
        priv["releases"]["shared-assets"]["assets"].append({
            "target": ".openclaw/workspace-butler/USER.md",
            "source": "implementation/butler-core/workspace/USER.md.example",
            "kind": "file",
            "mode": "0644",
            "template": False,
        })
        errors = collect_manifest_errors(priv, repo_root=REPO_ROOT, check_sources=False)
        self.assertTrue(any("private/runtime path" in e for e in errors), errors)

        # 3. Cron job pointing at prompt owned by another release.
        bad_cron = copy.deepcopy(base)
        bad_cron["releases"]["butler-core"]["cron_jobs"].append({
            "agent_id": "butler",
            "name": "stray-job",
            "prompt_target": ".openclaw/workspace-butler/state/project-digest-daily-cron-prompt.txt",
            "prompt_source": "implementation/butler-core/workspace/state/project-digest-daily-cron-prompt.txt",
            "template": False,
        })
        errors = collect_manifest_errors(bad_cron, repo_root=REPO_ROOT, check_sources=False)
        self.assertTrue(any("not owned as a file asset by butler-core" in e for e in errors), errors)

        # 4. Template flag disagrees with placeholders in source file.
        bad_tpl = copy.deepcopy(base)
        for asset in bad_tpl["releases"]["bamberg-edition"]["assets"]:
            if asset["target"] == ".openclaw/workspace-bamberg-news/AGENTS.md":
                asset["template"] = False
        errors = collect_manifest_errors(bad_tpl, repo_root=REPO_ROOT, check_sources=True)
        self.assertTrue(any("template=False disagrees" in e for e in errors), errors)


class IsolatedDeployIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._repo_tmp = tempfile.TemporaryDirectory()
        cls.template_repo = Path(cls._repo_tmp.name).resolve() / "template-repo"
        cls.template_repo.mkdir()
        cls.base_commit = _create_isolated_repo_snapshot(cls.template_repo)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._repo_tmp.cleanup()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.repo = root / "repo"
        shutil.copytree(self.template_repo, self.repo)
        self.home = root / "fake-home"
        self.home.mkdir()
        self.state_dir = root / "deploy-state"
        self.manifest = load_manifest(self.repo / "implementation/deploy/manifest.json")
        self.env = {
            "HOME": str(self.home),
            "BUTLER_OWNER_TELEGRAM_ID": "777000111",
            "BUTLER_DEPLOY_SKIP_LAUNCHCTL": "1",
        }
        self.cron = FakeOpenClawCronClient(_make_fake_cron_jobs(self.manifest), home=self.home)
        self.adapter = FakeRuntimeAdapter(env=self.env)

    def _seed_private_files(self) -> dict[str, bytes]:
        private_samples = {
            ".openclaw/openclaw.json": b'{"channels":{"telegram":{"accounts":{"butler":{"allowFrom":["777000111"]}}}}}\n',
            ".openclaw/workspace-butler/USER.md": b"PRIVATE OWNER PROFILE\n",
            ".openclaw/workspace-butler/config/ai-settings.json": b'{"private_route":true}\n',
            ".openclaw/workspace-butler/state/ingest-sources.json": b'{"groups":["private"]}\n',
            ".openclaw/workspace-butler/state/memory-index.db": b"SQLITE_FAKE_DB",
            ".openclaw/workspace-butler/credentials/youtube/token.json": b'{"token":"secret-butler"}\n',
            ".openclaw/workspace-butler/runs/news-video/ep1/SUCCESS": b"ok\n",
            ".openclaw/workspace-bamberg-news/credentials/youtube/client_secret.json": b'{"client":"secret-bamberg"}\n',
            ".openclaw/workspace-bamberg-news/state/youtube-destination.json": b'{"channel_id":"UCtestBamberg12345"}\n',
        }
        for rel, content in private_samples.items():
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return private_samples

    def test_deploy_requires_owner_authorization_and_read_only_commands_do_not_mutate_disk(self) -> None:
        with self.assertRaises(AuthorizationError):
            deploy_release(
                "shared-assets",
                commit_ref=self.base_commit,
                authorize="",
                repo_root=self.repo,
                home=self.home,
                state_dir=self.state_dir,
                env=self.env,
                cron_client=self.cron,
                runtime_adapter=self.adapter,
            )
        self.assertFalse(self.state_dir.exists())
        self.assertEqual(list(self.home.iterdir()), [])

        # CLI subprocess: missing --authorize exits non-zero; status & drift require no --authorize and write nothing!
        cmd = str(DEPLOY_ROOT / "bin/deploy-shared-assets")
        sub_env = {**os.environ, "HOME": str(self.home), "BUTLER_OWNER_TELEGRAM_ID": "777000111"}
        denied = subprocess.run(
            [cmd, "deploy", "--commit", self.base_commit, "--repo", str(self.repo), "--home", str(self.home), "--state-dir", str(self.state_dir)],
            capture_output=True, text=True, env=sub_env,
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("authorize", denied.stderr.lower())
        self.assertFalse(self.state_dir.exists())

        status_res = subprocess.run(
            [cmd, "status", "--json", "--home", str(self.home), "--state-dir", str(self.state_dir)],
            capture_output=True, text=True, env=sub_env,
        )
        self.assertEqual(status_res.returncode, 0, status_res.stderr)
        self.assertEqual(json.loads(status_res.stdout)["status"], "uninstalled")
        self.assertFalse(self.state_dir.exists())

        drift_res = subprocess.run(
            [cmd, "drift", "--json", "--repo", str(self.repo), "--home", str(self.home), "--state-dir", str(self.state_dir)],
            capture_output=True, text=True, env=sub_env,
        )
        self.assertEqual(drift_res.returncode, 2)
        self.assertEqual(json.loads(drift_res.stdout)["status"], "uninstalled")
        self.assertFalse(self.state_dir.exists())

    def test_dirty_working_tree_ignored_and_dual_renderer_copies_and_crons_verified(self) -> None:
        private_samples = self._seed_private_files()

        # Dirty the working tree heavily WITHOUT committing!
        renderer_src = self.repo / SHARED_RENDERER_SOURCE
        committed_renderer_bytes = renderer_src.read_bytes()
        renderer_src.write_bytes(committed_renderer_bytes + b"\n# UNCOMMITTED_DIRTY_EDIT\n")
        (self.repo / "implementation/butler-core/workspace/AGENTS.md").write_text("DIRTY AGENTS\n", encoding="utf-8")
        (self.repo / "implementation/butler-core/workspace/lib/untracked_dirty.py").write_text("# untracked\n", encoding="utf-8")

        record = deploy_release(
            "shared-assets",
            commit_ref=self.base_commit,
            authorize="owner-approved-test-1",
            repo_root=self.repo,
            home=self.home,
            state_dir=self.state_dir,
            env=self.env,
            cron_client=self.cron,
            runtime_adapter=self.adapter,
        )
        self.assertEqual(record["status"], "verified")
        self.assertTrue(record["verified"])
        self.assertEqual(record["commit"], self.base_commit)
        self.assertEqual(len(record["cron_jobs"]), 12)
        self.assertTrue(record["verification"]["renderer_copies"]["copies_identical"])

        # Both copies of news_video.py match the COMMITTED bytes, NOT the dirty working tree!
        expected_sha = sha256_bytes(committed_renderer_bytes)
        for target_rel in SHARED_RENDERER_TARGETS:
            live = self.home / target_rel
            self.assertTrue(live.is_file())
            self.assertEqual(sha256_file(live), expected_sha)
            self.assertNotIn(b"UNCOMMITTED_DIRTY_EDIT", live.read_bytes())

        # Template rendering substituted {{HOME}} and {{OWNER_TELEGRAM_ID}} cleanly.
        agents_text = (self.home / ".openclaw/workspace-butler/AGENTS.md").read_text(encoding="utf-8")
        self.assertNotIn("{{HOME}}", agents_text)
        self.assertNotIn("{{OWNER_TELEGRAM_ID}}", agents_text)
        self.assertIn(str(self.home), agents_text)
        self.assertIn("777000111", agents_text)
        self.assertNotIn("DIRTY AGENTS", agents_text)

        # Untracked dirty file was never installed.
        self.assertFalse((self.home / ".openclaw/workspace-butler/lib/untracked_dirty.py").exists())

        # All private files remain untouched byte-for-byte.
        for rel, original in private_samples.items():
            self.assertEqual((self.home / rel).read_bytes(), original)

        # All 12 OpenClaw cron jobs have rendered prompts and preserved schedule/delivery.
        live_jobs = {f"{j['agent_id']}:{j['name']}": j for j in self.cron.list_jobs()}
        for spec in self.manifest["releases"]["shared-assets"]["cron_jobs"]:
            key = f"{spec['agent_id']}:{spec['name']}"
            disk_prompt = (self.home / spec["prompt_target"]).read_text(encoding="utf-8")
            self.assertEqual(live_jobs[key]["message"].strip(), disk_prompt.strip())
            self.assertNotIn("{{HOME}}", live_jobs[key]["message"])
            self.assertEqual(live_jobs[key]["delivery"], {"mode": "none"})

        # Clean read-only drift check passes with zero local drift!
        drift = run_drift(
            "shared-assets",
            repo_root=self.repo,
            home=self.home,
            state_dir=self.state_dir,
            env=self.env,
            cron_client=self.cron,
            runtime_adapter=self.adapter,
        )
        self.assertEqual(drift["status"], "clean")
        self.assertFalse(drift["has_local_drift"])
        self.assertEqual(drift["changed"], [])
        self.assertEqual(drift["missing"], [])
        self.assertEqual(drift["leftover"], [])
        self.assertTrue(drift["renderer_copies"]["copies_identical"])
        for t in SHARED_RENDERER_TARGETS:
            self.assertEqual(drift["renderer_copies"]["copies"][t]["status"], "ok")

    def test_independent_drift_of_butler_and_bamberg_renderer_copies_plus_changed_missing_leftover_and_newer_repo(self) -> None:
        self._seed_private_files()
        deploy_release(
            "shared-assets",
            commit_ref=self.base_commit,
            authorize="owner-approved-drift",
            repo_root=self.repo,
            home=self.home,
            state_dir=self.state_dir,
            env=self.env,
            cron_client=self.cron,
            runtime_adapter=self.adapter,
        )

        butler_copy = self.home / SHARED_RENDERER_TARGETS[0]
        bamberg_copy = self.home / SHARED_RENDERER_TARGETS[1]
        original_renderer = butler_copy.read_bytes()

        # 1. Modify ONLY Butler's copy -> independent drift reported for Butler only!
        butler_copy.write_bytes(original_renderer + b"\n# butler local edit\n")
        d1 = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(d1["has_local_drift"])
        self.assertEqual(d1["renderer_copies"]["copies"][SHARED_RENDERER_TARGETS[0]]["status"], "changed")
        self.assertEqual(d1["renderer_copies"]["copies"][SHARED_RENDERER_TARGETS[1]]["status"], "ok")
        self.assertFalse(d1["renderer_copies"]["copies_identical"])

        # 2. Restore Butler's copy and modify ONLY Bamberg's copy -> independent drift reported for Bamberg only!
        butler_copy.write_bytes(original_renderer)
        bamberg_copy.write_bytes(original_renderer + b"\n# bamberg local edit\n")
        d2 = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(d2["has_local_drift"])
        self.assertEqual(d2["renderer_copies"]["copies"][SHARED_RENDERER_TARGETS[0]]["status"], "ok")
        self.assertEqual(d2["renderer_copies"]["copies"][SHARED_RENDERER_TARGETS[1]]["status"], "changed")
        self.assertFalse(d2["renderer_copies"]["copies_identical"])
        bamberg_copy.write_bytes(original_renderer)

        # 3. Missing file, executable mode mismatch, and leftover files (while ignoring private + other-release files).
        (self.home / ".openclaw/workspace-butler/bin/butler-doctor").unlink()
        (self.home / ".openclaw/workspace-butler/bin/butler-status").chmod(0o644)
        (self.home / ".openclaw/workspace-butler/lib/vault.py.bak").write_text("backup", encoding="utf-8")
        (self.home / ".openclaw/workspace-butler/lib/stray_helper.py").write_text("stray", encoding="utf-8")
        (self.home / ".openclaw/workspace-butler/state/old-unused-cron-prompt.txt").write_text("old", encoding="utf-8")
        # File owned by butler-core in workspace-butler/lib must NOT be flagged as leftover!
        (self.home / ".openclaw/workspace-butler/lib/butler_core_client.py").write_text("# core client", encoding="utf-8")

        d3 = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertIn(".openclaw/workspace-butler/bin/butler-doctor", d3["missing"])
        self.assertTrue(any(c["target"] == ".openclaw/workspace-butler/bin/butler-status" and c["reason"] == "mode_mismatch" for c in d3["changed"]))
        leftover_targets = {item["target"] for item in d3["leftover"]}
        self.assertIn(".openclaw/workspace-butler/lib/vault.py.bak", leftover_targets)
        self.assertIn(".openclaw/workspace-butler/lib/stray_helper.py", leftover_targets)
        self.assertIn(".openclaw/workspace-butler/state/old-unused-cron-prompt.txt", leftover_targets)
        self.assertNotIn(".openclaw/workspace-butler/lib/butler_core_client.py", leftover_targets)
        self.assertNotIn(".openclaw/workspace-butler/state/ingest-sources.json", leftover_targets)

        # Clean up local edits so live host matches base_commit cleanly again.
        (self.home / ".openclaw/workspace-butler/lib/vault.py.bak").unlink()
        (self.home / ".openclaw/workspace-butler/lib/stray_helper.py").unlink()
        (self.home / ".openclaw/workspace-butler/state/old-unused-cron-prompt.txt").unlink()
        deploy_release("shared-assets", commit_ref=self.base_commit, authorize="owner-restore", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)

        # 4. Commit a newer repo revision C2 without deploying -> NO local drift, repo_comparison reports newer commit!
        renderer_src = self.repo / SHARED_RENDERER_SOURCE
        renderer_src.write_bytes(renderer_src.read_bytes() + b"\n# committed in C2\n")
        _git(self.repo, "add", SHARED_RENDERER_SOURCE)
        _git(self.repo, "commit", "-m", "update renderer in C2")
        c2 = _git(self.repo, "rev-parse", "HEAD")

        d4 = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, compare_ref="HEAD", env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(d4["status"], "clean")
        self.assertFalse(d4["has_local_drift"])
        self.assertTrue(d4["has_repo_updates"])
        self.assertEqual(d4["recorded_commit"], self.base_commit)
        self.assertEqual(d4["repo_comparison"]["commit"], c2)
        self.assertFalse(d4["repo_comparison"]["matches_recorded"])
        self.assertTrue(d4["repo_comparison"]["newer_than_recorded"])
        self.assertIn(SHARED_RENDERER_SOURCE, d4["repo_comparison"]["changed_in_repo"])

    def test_obsolete_file_removed_on_upgrade_and_backed_up(self) -> None:
        self._seed_private_files()
        deploy_release("shared-assets", commit_ref=self.base_commit, authorize="owner-c1", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)

        # Commit C2 removes one managed doc from manifest and repo.
        removed_target = ".openclaw/workspace-butler/docs/markview.md"
        removed_source = "implementation/butler-core/workspace/docs/markview.md"
        manifest_path = self.repo / "implementation/deploy/manifest.json"
        m2 = json.loads(manifest_path.read_text(encoding="utf-8"))
        m2["releases"]["shared-assets"]["assets"] = [
            a for a in m2["releases"]["shared-assets"]["assets"] if a["target"] != removed_target
        ]
        manifest_path.write_text(json.dumps(m2, indent=2) + "\n", encoding="utf-8")
        (self.repo / removed_source).unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "remove markview.md from manifest")
        c2 = _git(self.repo, "rev-parse", "HEAD")

        rec2 = deploy_release("shared-assets", commit_ref=c2, authorize="owner-c2", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(rec2["verified"])
        self.assertFalse((self.home / removed_target).exists())
        self.assertIn(removed_target, rec2["verification"]["obsolete_removed"])
        self.assertTrue((Path(rec2["backup_dir"]) / removed_target).is_file())

        # If that obsolete file reappears on disk, read-only drift flags it as leftover!
        (self.home / removed_target).write_text("stale leftover doc", encoding="utf-8")
        dr = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(dr["has_local_drift"])
        self.assertTrue(any(item["target"] == removed_target for item in dr["leftover"]))

    def test_bamberg_edition_deploy_verifies_edition_crons_and_preserves_youtube_secrets(self) -> None:
        private_samples = self._seed_private_files()

        # Required rollout order: shared-assets first (provides shared news_video.py), then bamberg-edition.
        deploy_release("shared-assets", commit_ref=self.base_commit, authorize="owner-order-1", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        rec = deploy_release("bamberg-edition", commit_ref=self.base_commit, authorize="owner-order-2", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)

        self.assertEqual(rec["status"], "verified")
        self.assertTrue(rec["verified"])
        self.assertEqual(len(rec["cron_jobs"]), 2)
        self.assertEqual(rec["verification"]["edition"]["edition_id"], "bamberg-news")
        self.assertEqual(rec["verification"]["edition"]["timezone"], "Europe/Berlin")

        # Bamberg AGENTS.md rendered cleanly; private YouTube credentials & destination preserved.
        agents = (self.home / ".openclaw/workspace-bamberg-news/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(str(self.home), agents)
        self.assertIn("777000111", agents)
        self.assertNotIn("{{HOME}}", agents)
        self.assertEqual(
            (self.home / ".openclaw/workspace-bamberg-news/credentials/youtube/client_secret.json").read_bytes(),
            private_samples[".openclaw/workspace-bamberg-news/credentials/youtube/client_secret.json"],
        )
        self.assertEqual(
            (self.home / ".openclaw/workspace-bamberg-news/state/youtube-destination.json").read_bytes(),
            private_samples[".openclaw/workspace-bamberg-news/state/youtube-destination.json"],
        )

        # Bamberg drift is clean and does NOT flag shared-assets' news_video.py as a leftover!
        drift = run_drift("bamberg-edition", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(drift["status"], "clean")
        self.assertFalse(drift["has_local_drift"])
        self.assertEqual(drift["leftover"], [])

        # Editing Bamberg cron prompt message in OpenClaw is caught by read-only drift!
        for job in self.cron.jobs:
            if job["name"] == "bamberg-news-morning":
                job["payload"]["message"] = "stale bamberg prompt"
        drift_after = run_drift("bamberg-edition", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(drift_after["has_local_drift"])
        self.assertEqual(len(drift_after["cron_drift"]["message_mismatches"]), 1)
        self.assertEqual(drift_after["cron_drift"]["message_mismatches"][0]["name"], "bamberg-news-morning")

    def test_end_to_end_cli_subprocess_with_fake_openclaw_binary(self) -> None:
        self._seed_private_files()
        deploy_release("shared-assets", commit_ref=self.base_commit, authorize="owner-pre", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)

        # Create a real executable fake openclaw script that emits a warning line before JSON.
        store_path = Path(self.tmp.name) / "openclaw-jobs-store.json"
        store_path.write_text(json.dumps({"jobs": _make_fake_cron_jobs(self.manifest)}), encoding="utf-8")
        fake_oc = Path(self.tmp.name) / "fake-openclaw"
        fake_oc.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"store = Path({str(store_path)!r})\n"
            "data = json.loads(store.read_text(encoding='utf-8'))\n"
            "args = sys.argv[1:]\n"
            "if args[:3] == ['cron', 'list', '--all']:\n"
            "    print('[warn] sample openclaw notice')\n"
            "    print(json.dumps(data))\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['cron', 'edit']:\n"
            "    job_id = args[2]\n"
            "    msg = args[args.index('--message') + 1]\n"
            "    for j in data['jobs']:\n"
            "        if j['id'] == job_id:\n"
            "            j['payload']['message'] = msg\n"
            "            store.write_text(json.dumps(data), encoding='utf-8')\n"
            "            sys.exit(0)\n"
            "    sys.exit(1)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        fake_oc.chmod(0o755)

        sub_env = {
            **os.environ,
            "HOME": str(self.home),
            "BUTLER_OWNER_TELEGRAM_ID": "777000111",
            "BUTLER_OPENCLAW_BIN": str(fake_oc),
        }
        cmd = str(DEPLOY_ROOT / "bin/deploy-bamberg-edition")
        dep = subprocess.run(
            [cmd, "deploy", "--commit", self.base_commit, "--authorize", "owner-cli-ok", "--json", "--repo", str(self.repo), "--home", str(self.home), "--state-dir", str(self.state_dir)],
            capture_output=True, text=True, env=sub_env,
        )
        self.assertEqual(dep.returncode, 0, dep.stderr)
        payload = json.loads(dep.stdout)
        self.assertTrue(payload["verified"])
        self.assertEqual(len(payload["cron_jobs"]), 2)

        dr = subprocess.run(
            [cmd, "drift", "--json", "--repo", str(self.repo), "--home", str(self.home), "--state-dir", str(self.state_dir)],
            capture_output=True, text=True, env=sub_env,
        )
        self.assertEqual(dr.returncode, 0, dr.stderr)
        self.assertEqual(json.loads(dr.stdout)["status"], "clean")

        # Verify JSON extractor directly on noisy output.
        self.assertEqual(extract_json_payload("noise\n{\"jobs\": []}\ntrailer"), {"jobs": []})

    def test_openclaw_missing_job_mismatch_and_schedule_mutation_block_verified_success(self) -> None:
        self._seed_private_files()
        deploy_release("shared-assets", commit_ref=self.base_commit, authorize="owner-pre", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)

        # 1. Missing OpenClaw job blocks verified success & leaves incomplete record!
        cron_missing = FakeOpenClawCronClient([j for j in _make_fake_cron_jobs(self.manifest) if j["name"] != "bamberg-news-evening"], home=self.home)
        with self.assertRaises(OpenClawCronError):
            deploy_release("bamberg-edition", commit_ref=self.base_commit, authorize="owner-fail-1", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=cron_missing, runtime_adapter=self.adapter)
        rec = load_record(self.state_dir, "bamberg-edition")
        self.assertEqual(rec["status"], "incomplete")
        self.assertFalse(rec["verified"])
        dr = run_drift("bamberg-edition", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=cron_missing, runtime_adapter=self.adapter)
        self.assertTrue(dr["deployment_incomplete"])
        self.assertTrue(dr["has_local_drift"])
        self.assertEqual(dr["cron_drift"]["missing_jobs"][0]["name"], "bamberg-news-evening")

        # 2. Stored message mismatch after edit blocks verified success!
        cron_corrupt = FakeOpenClawCronClient(_make_fake_cron_jobs(self.manifest), home=self.home)
        cron_corrupt.corrupt_edit_for.add("bamberg-news-morning")
        with self.assertRaises(OpenClawCronError):
            deploy_release("bamberg-edition", commit_ref=self.base_commit, authorize="owner-fail-2", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=cron_corrupt, runtime_adapter=self.adapter)
        self.assertEqual(load_record(self.state_dir, "bamberg-edition")["status"], "incomplete")

        # 3. Schedule mutation during edit blocks verified success!
        cron_sched = FakeOpenClawCronClient(_make_fake_cron_jobs(self.manifest), home=self.home)
        cron_sched.mutate_schedule_for.add("bamberg-news-morning")
        with self.assertRaises(OpenClawCronError):
            deploy_release("bamberg-edition", commit_ref=self.base_commit, authorize="owner-fail-3", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=cron_sched, runtime_adapter=self.adapter)
        self.assertEqual(load_record(self.state_dir, "bamberg-edition")["status"], "incomplete")

    def test_interrupted_partial_deploy_marks_incomplete_and_rerun_recovers_safely(self) -> None:
        private_samples = self._seed_private_files()

        # First: clean verified install at base_commit.
        first = deploy_release("shared-assets", commit_ref=self.base_commit, authorize="owner-v1", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(first["verified"])

        # Simulate crash halfway through a second deploy!
        counter = {"n": 0}
        def crash_mid_copy(target_rel: str) -> None:
            counter["n"] += 1
            if counter["n"] == 5:
                raise RuntimeError("simulated disk interruption mid-install")

        with self.assertRaisesRegex(RuntimeError, "simulated disk interruption"):
            deploy_release(
                "shared-assets",
                commit_ref=self.base_commit,
                authorize="owner-v2-interrupted",
                repo_root=self.repo,
                home=self.home,
                state_dir=self.state_dir,
                env=self.env,
                cron_client=self.cron,
                runtime_adapter=self.adapter,
                on_before_file_install=crash_mid_copy,
            )

        incomplete = load_record(self.state_dir, "shared-assets")
        self.assertEqual(incomplete["status"], "incomplete")
        self.assertFalse(incomplete["verified"])
        self.assertEqual(incomplete["failed_stage"], "install")
        self.assertEqual(incomplete["previous_verified_commit"], self.base_commit)
        first_backup_dir = Path(incomplete["backup_dir"])
        self.assertTrue(first_backup_dir.is_dir())

        st = get_status("shared-assets", home=self.home, state_dir=self.state_dir)
        self.assertEqual(st["status"], "incomplete")
        self.assertFalse(st["verified"])

        dr = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(dr["deployment_incomplete"])
        self.assertTrue(dr["has_local_drift"])

        # Recovery: re-running deploy recovers cleanly, keeps private files, and creates a distinct backup dir!
        recovered = deploy_release(
            "shared-assets",
            commit_ref=self.base_commit,
            authorize="owner-v2-recover",
            repo_root=self.repo,
            home=self.home,
            state_dir=self.state_dir,
            env=self.env,
            cron_client=self.cron,
            runtime_adapter=self.adapter,
        )
        self.assertEqual(recovered["status"], "verified")
        self.assertTrue(recovered["verified"])
        self.assertNotEqual(Path(recovered["backup_dir"]), first_backup_dir)
        self.assertTrue(first_backup_dir.is_dir())
        for rel, original in private_samples.items():
            self.assertEqual((self.home / rel).read_bytes(), original)

        dr_ok = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(dr_ok["status"], "clean")
        self.assertFalse(dr_ok["has_local_drift"])

    def test_template_missing_owner_id_fails_closed_before_touching_disk(self) -> None:
        empty_env = {"HOME": str(self.home)}
        with self.assertRaises(TemplateResolutionError):
            deploy_release(
                "shared-assets",
                commit_ref=self.base_commit,
                authorize="owner-no-id",
                repo_root=self.repo,
                home=self.home,
                state_dir=self.state_dir,
                env=empty_env,
                cron_client=self.cron,
                runtime_adapter=self.adapter,
            )
        self.assertFalse(self.state_dir.exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_butler_core_deploy_verifies_commit_does_not_auto_activate_policy_and_detects_runtime_drift(self) -> None:
        rec = deploy_release(
            "butler-core",
            commit_ref=self.base_commit,
            authorize="owner-core-1",
            repo_root=self.repo,
            home=self.home,
            state_dir=self.state_dir,
            env=self.env,
            cron_client=self.cron,
            runtime_adapter=self.adapter,
        )
        self.assertEqual(rec["status"], "verified")
        self.assertTrue(rec["verified"])
        self.assertEqual(rec["verification"]["daemon_commit"], self.base_commit)
        self.assertFalse(rec["verification"]["policy_config_auto_activated"])
        self.assertEqual(self.adapter.core_active_config, 7)
        self.assertEqual(self.adapter.core_launcher_rebuilds, 1)

        # Second deploy with unchanged launcher.swift preserves ButlerCore.app (no rebuild!).
        deploy_release("butler-core", commit_ref=self.base_commit, authorize="owner-core-2", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(self.adapter.core_launcher_rebuilds, 1)

        # Clean drift check.
        dr = run_drift("butler-core", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(dr["status"], "clean")
        self.assertFalse(dr["has_local_drift"])

        # Running daemon with stale commit is detected by read-only drift!
        self.adapter.core_running_commit = "0" * 40
        dr_stale = run_drift("butler-core", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(dr_stale["has_local_drift"])
        self.assertTrue(any(item["component"] == "butler-core-daemon" and item["reason"] == "commit_mismatch" for item in dr_stale["runtime_drift"]))

        # Stale commit returned on deploy blocks verified success (record stays incomplete)!
        self.adapter.core_force_stale_commit = "1" * 40
        with self.assertRaises(VerificationError):
            deploy_release("butler-core", commit_ref=self.base_commit, authorize="owner-core-stale", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(load_record(self.state_dir, "butler-core")["status"], "incomplete")

        # Unexpected policy config change during deploy also fails and leaves incomplete!
        self.adapter.core_force_stale_commit = None
        self.adapter.core_force_config_change = True
        with self.assertRaises(RuntimeAdapterError):
            deploy_release("butler-core", commit_ref=self.base_commit, authorize="owner-core-cfg", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(load_record(self.state_dir, "butler-core")["status"], "incomplete")

    def test_ambient_awareness_deploy_preserves_tcc_mcporter_refuses_enrollment_and_detects_ui_drift(self) -> None:
        # Seed existing mcporter.json with another MCP server to verify it is preserved.
        mcporter_path = self.home / ".openclaw/workspace-butler/config/mcporter.json"
        mcporter_path.parent.mkdir(parents=True, exist_ok=True)
        mcporter_path.write_text(json.dumps({"mcpServers": {"markview-control": {"command": "/bin/mv"}}}), encoding="utf-8")

        rec = deploy_release(
            "ambient-awareness",
            commit_ref=self.base_commit,
            authorize="owner-ambient-1",
            repo_root=self.repo,
            home=self.home,
            state_dir=self.state_dir,
            env=self.env,
            cron_client=self.cron,
            runtime_adapter=self.adapter,
        )
        self.assertEqual(rec["status"], "verified")
        self.assertTrue(rec["verified"])
        self.assertEqual(rec["verification"]["daemon_commit"], self.base_commit)
        self.assertEqual(rec["verification"]["ui_app_commit"], self.base_commit)
        self.assertEqual(self.adapter.ambient_launcher_rebuilds, 1)

        # mcporter.json preserved markview-control while adding butler-ambient!
        mcporter = json.loads(mcporter_path.read_text(encoding="utf-8"))
        self.assertIn("markview-control", mcporter["mcpServers"])
        self.assertIn("butler-ambient", mcporter["mcpServers"])

        # Re-deploying with unchanged launcher.swift preserves ButlerAwareness.app (TCC intact)!
        deploy_release("ambient-awareness", commit_ref=self.base_commit, authorize="owner-ambient-2", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(self.adapter.ambient_launcher_rebuilds, 1)

        # Refuses mid-enrollment BEFORE touching deployment state (existing verified record stays verified!).
        self.adapter.ambient_enrollment_stage = "recording"
        with self.assertRaisesRegex(RuntimeAdapterError, "enrollment in progress"):
            deploy_release("ambient-awareness", commit_ref=self.base_commit, authorize="owner-ambient-enroll", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(load_record(self.state_dir, "ambient-awareness")["status"], "verified")
        self.adapter.ambient_enrollment_stage = None

        # Modifying launcher.swift in a new commit C2 triggers ButlerAwareness.app rebuild.
        launcher = self.repo / "implementation/ambient-awareness/butler_ambient/native/launcher.swift"
        launcher.write_text(launcher.read_text(encoding="utf-8") + "\n// launcher updated in C2\n", encoding="utf-8")
        _git(self.repo, "add", "implementation/ambient-awareness/butler_ambient/native/launcher.swift")
        _git(self.repo, "commit", "-m", "update ambient launcher")
        c2 = _git(self.repo, "rev-parse", "HEAD")

        rec2 = deploy_release("ambient-awareness", commit_ref=c2, authorize="owner-ambient-c2", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(rec2["verified"])
        self.assertEqual(self.adapter.ambient_launcher_rebuilds, 2)

        # Clean drift check at C2.
        dr_clean = run_drift("ambient-awareness", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(dr_clean["status"], "clean")
        self.assertFalse(dr_clean["has_local_drift"])

        # Tampering with Butler.app binary is caught by read-only drift!
        (self.home / "Applications/Butler.app/Contents/MacOS/Butler").write_bytes(b"tampered-ui-binary")
        dr_ui = run_drift("ambient-awareness", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(dr_ui["has_local_drift"])
        self.assertTrue(any(item["component"] == "Applications/Butler.app/Contents/MacOS/Butler" and item["reason"] == "binary_sha_mismatch" for item in dr_ui["runtime_drift"]))

    def test_signal_interruption_marks_deployment_incomplete_and_restores_handler(self) -> None:
        import signal
        self._seed_private_files()
        orig_handler = signal.getsignal(signal.SIGTERM)

        def trigger_sigterm(target_rel: str) -> None:
            os.kill(os.getpid(), signal.SIGTERM)

        with self.assertRaises(BaseException):
            deploy_release(
                "shared-assets",
                commit_ref=self.base_commit,
                authorize="owner-sigterm",
                repo_root=self.repo,
                home=self.home,
                state_dir=self.state_dir,
                env=self.env,
                cron_client=self.cron,
                runtime_adapter=self.adapter,
                on_before_file_install=trigger_sigterm,
            )

        self.assertIs(signal.getsignal(signal.SIGTERM), orig_handler)
        rec = load_record(self.state_dir, "shared-assets")
        self.assertEqual(rec["status"], "incomplete")
        self.assertFalse(rec["verified"])
        self.assertIn("interrupted by signal", rec["error"])

    def test_legacy_butler_core_deploy_main_never_auto_activates_policy_config(self) -> None:
        source = (REPO_ROOT / "implementation/butler-core/deploy.py").read_text(encoding="utf-8")
        main_body = source.split("def main():", 1)[1]
        self.assertNotIn("activate_offline(", main_body)
        self.assertIn("deploy-butler-core", source)

    def test_prune_leftovers_backs_up_and_cleans_unmanaged_backups_preserving_private_files(self) -> None:
        private_samples = self._seed_private_files()
        stray_bak = self.home / ".openclaw/workspace-butler/lib/vault.py.bak-legacy"
        stray_bak.parent.mkdir(parents=True, exist_ok=True)
        stray_bak.write_text("# old backup\n", encoding="utf-8")

        # Default deploy does NOT delete stray leftovers; drift reports it.
        deploy_release("shared-assets", commit_ref=self.base_commit, authorize="owner-keep", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(stray_bak.is_file())
        dr1 = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertTrue(any(item["target"] == ".openclaw/workspace-butler/lib/vault.py.bak-legacy" for item in dr1["leftover"]))

        # Explicit --prune-leftovers backs it up and removes it cleanly while preserving private files.
        rec = deploy_release("shared-assets", commit_ref=self.base_commit, authorize="owner-prune", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, prune_leftovers=True, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertFalse(stray_bak.exists())
        self.assertIn(".openclaw/workspace-butler/lib/vault.py.bak-legacy", rec["verification"]["leftovers_pruned"])
        backed_up = Path(rec["backup_dir"]) / ".openclaw/workspace-butler/lib/vault.py.bak-legacy"
        self.assertTrue(backed_up.is_file())
        self.assertEqual(backed_up.read_text(encoding="utf-8"), "# old backup\n")
        for rel, original in private_samples.items():
            self.assertEqual((self.home / rel).read_bytes(), original)
        dr2 = run_drift("shared-assets", repo_root=self.repo, home=self.home, state_dir=self.state_dir, env=self.env, cron_client=self.cron, runtime_adapter=self.adapter)
        self.assertEqual(dr2["status"], "clean")
        self.assertEqual(dr2["leftover"], [])


if __name__ == "__main__":
    unittest.main()
