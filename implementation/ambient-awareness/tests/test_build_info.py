"""Tests for build-commit provenance in butler-ambient and Butler.app (REQ-002 / DEC-002)."""
from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build_app
import butler_ambient
from butler_ambient import _build_info, build_commit, build_info
from butler_ambient.service import Service
from butler_ambient.store import Store


class BuildInfoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="butler-ambient-build-info-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(_build_info.reload_build_info)

    def test_absent_release_file_returns_none_fields(self):
        missing = self.tmp / "_release.json"
        with patch.object(_build_info, "_RELEASE_FILE", missing):
            _build_info.reload_build_info()
            self.assertIsNone(build_commit())
            self.assertEqual(build_info(), {"commit": None, "built_at": None, "version": None})

    def test_present_release_file_returns_exact_metadata(self):
        release = self.tmp / "_release.json"
        sha = "0123456789abcdef0123456789abcdef01234567"
        release.write_text(
            json.dumps({"commit": f" {sha} ", "built_at": "2026-12-08T12:00:00Z", "version": "0.12.9"}),
            encoding="utf-8",
        )
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            self.assertEqual(build_commit(), sha)
            info = build_info()
            self.assertEqual(info, {"commit": sha, "built_at": "2026-12-08T12:00:00Z", "version": "0.12.9"})
            info["commit"] = "tampered"
            self.assertEqual(build_commit(), sha)

    def test_malformed_release_file_degrades_to_none(self):
        release = self.tmp / "_release.json"
        release.write_text("not-json", encoding="utf-8")
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            self.assertIsNone(build_commit())
            self.assertEqual(build_info(), {"commit": None, "built_at": None, "version": None})

    def test_startup_value_is_cached_when_disk_changes_later(self):
        release = self.tmp / "_release.json"
        sha_initial = "1111111111111111111111111111111111111111"
        sha_later = "2222222222222222222222222222222222222222"
        release.write_text(
            json.dumps({"commit": sha_initial, "built_at": "2026-12-08T10:00:00Z", "version": "0.12.9"}),
            encoding="utf-8",
        )
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            self.assertEqual(build_commit(), sha_initial)

            release.write_text(
                json.dumps({"commit": sha_later, "built_at": "2026-12-08T11:00:00Z", "version": "0.12.10"}),
                encoding="utf-8",
            )
            self.assertEqual(build_commit(), sha_initial)
            self.assertEqual(build_info()["commit"], sha_initial)

            release.unlink()
            self.assertEqual(build_commit(), sha_initial)

    def test_import_captures_startup_commit_before_first_call(self):
        pkg_dir = self.tmp / "butler_ambient"
        pkg_dir.mkdir()
        shutil.copy2(ROOT / "butler_ambient/__init__.py", pkg_dir / "__init__.py")
        shutil.copy2(ROOT / "butler_ambient/_build_info.py", pkg_dir / "_build_info.py")
        sha_initial = "cccccccccccccccccccccccccccccccccccccccc"
        sha_later = "dddddddddddddddddddddddddddddddddddddddd"
        release = pkg_dir / "_release.json"
        release.write_text(json.dumps({"commit": sha_initial, "built_at": "2026-12-08T10:00:00Z", "version": "0.12.9"}))

        script = (
            "import json, pathlib, butler_ambient\n"
            f"assert pathlib.Path(butler_ambient.__file__).resolve() == pathlib.Path({str(pkg_dir / '__init__.py')!r}).resolve()\n"
            f"pathlib.Path({str(release)!r}).write_text(json.dumps({{'commit': {sha_later!r}}}))\n"
            "print(butler_ambient.build_commit())\n"
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(self.tmp)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=self.tmp,
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), sha_initial)


class ServiceStatusCommitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name))
        self.addCleanup(self.store.close)
        self.service = Service(self.store, Mock(), Mock(), Mock(), clock=lambda: 100.0, transport=Mock())
        self.addCleanup(self.service.stop)
        self.addCleanup(_build_info.reload_build_info)

    def test_status_reports_none_commit_when_unstamped(self):
        missing = Path(self.temp.name) / "_release.json"
        with patch.object(_build_info, "_RELEASE_FILE", missing):
            _build_info.reload_build_info()
            st = self.service.status()
        self.assertIn("commit", st)
        self.assertIsNone(st["commit"])
        self.assertEqual(st["version"], butler_ambient.__version__)

    def test_status_reports_installed_commit_sha(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        release = Path(self.temp.name) / "_release.json"
        release.write_text(json.dumps({"commit": sha, "built_at": "2026-12-08T12:00:00Z", "version": "0.12.9"}))
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            st = self.service.status()
        self.assertEqual(st["commit"], sha)
        self.assertEqual(st["version"], butler_ambient.__version__)


class BuildAppCommitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="butler-app-build-info-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "butler_ambient/assets").mkdir(parents=True)
        shutil.copy2(ROOT / "butler_ambient/__init__.py", self.tmp / "butler_ambient/__init__.py")
        for name in build_app.RESOURCES:
            (self.tmp / "butler_ambient/assets" / name).write_bytes(b"asset-" + name.encode("utf-8"))
        (self.tmp / "build").mkdir()
        panel = self.tmp / "build/butler-panel"
        panel.write_bytes(b"#!/bin/sh\nexit 0\n")
        panel.chmod(0o755)

    def test_build_writes_butler_git_commit_from_argument(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        app = build_app.build(commit=sha, root=self.tmp)
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        self.assertEqual(info["ButlerGitCommit"], sha)
        self.assertEqual(info["CFBundleIdentifier"], build_app.BUNDLE_ID)
        self.assertEqual(info["CFBundleShortVersionString"], butler_ambient.__version__)

    def test_build_reads_butler_build_commit_from_environment(self):
        sha = "fedcba9876543210fedcba9876543210fedcba98"
        with patch.dict(os.environ, {"BUTLER_BUILD_COMMIT": f"  {sha}  "}, clear=False):
            app = build_app.build(root=self.tmp)
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        self.assertEqual(info["ButlerGitCommit"], sha)

    def test_build_omits_butler_git_commit_when_unset(self):
        clean_env = {k: v for k, v in os.environ.items() if k != "BUTLER_BUILD_COMMIT"}
        with patch.dict(os.environ, clean_env, clear=True):
            app = build_app.build(root=self.tmp)
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        self.assertNotIn("ButlerGitCommit", info)

    def test_wheel_packages_release_json_when_present_and_handles_absence(self):
        copy_root = self.tmp / "pkg"
        copy_root.mkdir()
        shutil.copy2(ROOT / "pyproject.toml", copy_root / "pyproject.toml")
        shutil.copytree(
            ROOT / "butler_ambient",
            copy_root / "butler_ambient",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_release.json"),
        )
        sha = "deadbeef0123456789abcdef0123456789abcdef"
        release = copy_root / "butler_ambient/_release.json"
        release.write_text(
            json.dumps({"commit": sha, "built_at": "2026-12-08T12:00:00Z", "version": butler_ambient.__version__})
            + "\n",
            encoding="utf-8",
        )
        wheel_dir = copy_root / "build/wheels"
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--wheel-dir", str(wheel_dir), "."],
            cwd=copy_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        wheels = sorted(wheel_dir.glob("butler_ambient-*.whl"))
        self.assertEqual(len(wheels), 1)
        with zipfile.ZipFile(wheels[0]) as zf:
            self.assertIn("butler_ambient/_release.json", zf.namelist())
            payload = json.loads(zf.read("butler_ambient/_release.json").decode("utf-8"))
        self.assertEqual(payload["commit"], sha)

        # Remove _release.json (and setuptools build/lib copy) and verify unstamped wheel builds cleanly.
        release.unlink()
        stale_lib = copy_root / "build/lib/butler_ambient/_release.json"
        if stale_lib.exists():
            stale_lib.unlink()
        proc2 = subprocess.run(
            [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--wheel-dir", str(wheel_dir), "."],
            cwd=copy_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        with zipfile.ZipFile(wheels[0]) as zf:
            self.assertNotIn("butler_ambient/_release.json", zf.namelist())


if __name__ == "__main__":
    unittest.main()
