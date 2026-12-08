"""Tests for build-commit provenance in butler-core (REQ-002 / DEC-002)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import butler_core
from butler_core import _build_info, build_commit, build_info
from support import CoreCase


class BuildInfoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="butler-core-build-info-"))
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
        sha = "deadbeef0123456789abcdef0123456789abcdef"
        release.write_text(
            json.dumps({"commit": f" {sha} ", "built_at": "2026-12-08T12:00:00Z", "version": "0.22.0"}),
            encoding="utf-8",
        )
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            self.assertEqual(build_commit(), sha)
            info = build_info()
            self.assertEqual(info, {"commit": sha, "built_at": "2026-12-08T12:00:00Z", "version": "0.22.0"})
            # Returned dict must be a defensive copy.
            info["commit"] = "tampered"
            self.assertEqual(build_commit(), sha)

    def test_malformed_release_file_degrades_to_none(self):
        release = self.tmp / "_release.json"
        release.write_text("{not valid json", encoding="utf-8")
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            self.assertIsNone(build_commit())
            self.assertEqual(build_info(), {"commit": None, "built_at": None, "version": None})

        release.write_text(json.dumps({"commit": "   ", "built_at": 123, "version": ""}), encoding="utf-8")
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            self.assertIsNone(build_commit())
            self.assertEqual(build_info(), {"commit": None, "built_at": None, "version": None})

    def test_startup_value_is_cached_when_disk_changes_later(self):
        release = self.tmp / "_release.json"
        sha_initial = "1111111111111111111111111111111111111111"
        sha_later = "2222222222222222222222222222222222222222"
        release.write_text(
            json.dumps({"commit": sha_initial, "built_at": "2026-12-08T10:00:00Z", "version": "0.22.0"}),
            encoding="utf-8",
        )
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            self.assertEqual(build_commit(), sha_initial)

            # Overwrite the file on disk without restarting / reloading.
            release.write_text(
                json.dumps({"commit": sha_later, "built_at": "2026-12-08T11:00:00Z", "version": "0.22.1"}),
                encoding="utf-8",
            )
            self.assertEqual(build_commit(), sha_initial)
            self.assertEqual(build_info()["commit"], sha_initial)

            # Removing the file on disk also must not wipe the startup snapshot.
            release.unlink()
            self.assertEqual(build_commit(), sha_initial)

    def test_import_captures_startup_commit_before_first_call(self):
        # Verify in a real subprocess that importing butler_core captures _release.json
        # immediately at startup, even if _release.json is overwritten before build_commit() is called.
        pkg_dir = self.tmp / "butler_core"
        pkg_dir.mkdir()
        shutil.copy2(ROOT / "butler_core/__init__.py", pkg_dir / "__init__.py")
        shutil.copy2(ROOT / "butler_core/_build_info.py", pkg_dir / "_build_info.py")
        sha_initial = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        sha_later = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        release = pkg_dir / "_release.json"
        release.write_text(json.dumps({"commit": sha_initial, "built_at": "2026-12-08T10:00:00Z", "version": "0.22.0"}))

        script = (
            "import json, pathlib, butler_core\n"
            f"assert pathlib.Path(butler_core.__file__).resolve() == pathlib.Path({str(pkg_dir / '__init__.py')!r}).resolve()\n"
            f"pathlib.Path({str(release)!r}).write_text(json.dumps({{'commit': {sha_later!r}}}))\n"
            "print(butler_core.build_commit())\n"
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


class CoreDoctorCommitTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(_build_info.reload_build_info)

    def test_doctor_reports_none_commit_when_unstamped(self):
        missing = self.tmp / "_release.json"
        with patch.object(_build_info, "_RELEASE_FILE", missing):
            _build_info.reload_build_info()
            doc = self.core.doctor()
        self.assertIn("commit", doc)
        self.assertIsNone(doc["commit"])
        self.assertEqual(doc["core"], butler_core.__version__)

    def test_doctor_reports_installed_commit_sha(self):
        sha = "abcdef0123456789abcdef0123456789abcdef01"
        release = self.tmp / "_release.json"
        release.write_text(json.dumps({"commit": sha, "built_at": "2026-12-08T12:00:00Z", "version": "0.22.0"}))
        with patch.object(_build_info, "_RELEASE_FILE", release):
            _build_info.reload_build_info()
            doc = self.core.doctor()
        self.assertEqual(doc["commit"], sha)
        self.assertEqual(doc["core"], butler_core.__version__)


class MakefileBuildProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="butler-core-make-build-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _make_source_copy(self) -> Path:
        copy_root = self.tmp / "src"
        copy_root.mkdir()
        shutil.copy2(ROOT / "Makefile", copy_root / "Makefile")
        shutil.copy2(ROOT / "pyproject.toml", copy_root / "pyproject.toml")
        shutil.copytree(ROOT / "native", copy_root / "native")
        shutil.copytree(
            ROOT / "butler_core",
            copy_root / "butler_core",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_release.json"),
        )
        return copy_root

    def test_make_build_with_and_without_commit_stamps_wheel_and_keeps_source_clean(self):
        if shutil.which("swiftc") is None:
            self.skipTest("swiftc not available")
        copy_root = self._make_source_copy()
        sha = "deadbeef0123456789abcdef0123456789abcdef"
        env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "BUILD_COMMIT"}}
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        # 1. Stamped build via BUILD_COMMIT
        stamped = subprocess.run(
            ["make", "build", f"PYTHON={sys.executable}", f"BUILD_COMMIT={sha}"],
            cwd=copy_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(stamped.returncode, 0, stamped.stdout + stamped.stderr)
        self.assertFalse((copy_root / "butler_core/_release.json").exists())
        self.assertFalse((copy_root / "build/lib/butler_core/_release.json").exists())

        wheels = sorted((copy_root / "build/wheels").glob("butler_core-*.whl"))
        self.assertEqual(len(wheels), 1)
        with zipfile.ZipFile(wheels[0]) as zf:
            self.assertIn("butler_core/_release.json", zf.namelist())
            payload = json.loads(zf.read("butler_core/_release.json").decode("utf-8"))
        self.assertEqual(payload["commit"], sha)
        self.assertEqual(payload["version"], butler_core.__version__)
        self.assertTrue(isinstance(payload["built_at"], str) and payload["built_at"].endswith("Z"))

        # 2. Follow-up unstamped build must succeed and must NOT leak the previous _release.json
        unstamped = subprocess.run(
            ["make", "build", f"PYTHON={sys.executable}"],
            cwd=copy_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(unstamped.returncode, 0, unstamped.stdout + unstamped.stderr)
        self.assertFalse((copy_root / "butler_core/_release.json").exists())
        with zipfile.ZipFile(wheels[0]) as zf:
            self.assertNotIn("butler_core/_release.json", zf.namelist())


if __name__ == "__main__":
    unittest.main()
