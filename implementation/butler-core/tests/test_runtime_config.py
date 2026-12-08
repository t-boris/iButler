"""BUG-043: shared runtime configuration (runtime.json), dynamic Node/home/owner resolution,
Swift launcher compatibility, and repository-wide regression scan against hard-coded values.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from butler_core import runtime
from butler_core.adapters import butler as butler_adapters
from butler_core.adapters import openclaw as openclaw_adapter

CORE_ROOT = Path(__file__).resolve().parents[1]
IMPL_ROOT = CORE_ROOT.parent


def _make_fake_node(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "node"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


class RuntimeConfigUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "alt-user"
        self.home.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_node_bin_precedence_env_over_runtime_json_over_nvm_semver(self) -> None:
        nvm_old = self.home / ".nvm/versions/node/v22.9.0/bin"
        nvm_new = self.home / ".nvm/versions/node/v22.25.1/bin"
        nvm_not_exec = self.home / ".nvm/versions/node/v22.99.0/bin"
        _make_fake_node(nvm_old)
        _make_fake_node(nvm_new)
        nvm_not_exec.mkdir(parents=True)
        (nvm_not_exec / "node").write_text("not executable")
        (nvm_not_exec / "node").chmod(0o644)

        # Fallback picks highest numeric semver v22.* (v22.25.1 > v22.9.0), ignoring non-executable v22.99.0.
        self.assertEqual(runtime.node_bin_dir(home=self.home, env={"HOME": str(self.home), "PATH": ""}), nvm_new)
        self.assertEqual(runtime.node_executable(home=self.home, env={"HOME": str(self.home), "PATH": ""}), nvm_new / "node")

        # runtime.json overrides NVM discovery.
        cfg_bin = self.home / "custom-runtime-node/bin"
        _make_fake_node(cfg_bin)
        cfg_path = self.home / ".local/share/butler-core/runtime.json"
        cfg_path.parent.mkdir(parents=True)
        cfg_path.write_text(json.dumps({"schema": 1, "node_bin": str(cfg_bin)}))
        self.assertEqual(runtime.node_bin_dir(home=self.home, env={"HOME": str(self.home), "PATH": ""}), cfg_bin)

        # BUTLER_RUNTIME_CONFIG points at an alternate file.
        alt_cfg = self.home / "alt-runtime.json"
        alt_bin = self.home / "alt-node/bin"
        _make_fake_node(alt_bin)
        alt_cfg.write_text(json.dumps({"schema": 1, "node_bin": str(alt_bin / "node")}))
        env_alt = {"HOME": str(self.home), "PATH": "", "BUTLER_RUNTIME_CONFIG": str(alt_cfg)}
        self.assertEqual(runtime.node_bin_dir(home=self.home, env=env_alt), alt_bin)

        # BUTLER_NODE_BIN overrides both runtime.json and NVM (accepting either dir or binary path).
        env_bin = self.home / "override-node/bin"
        _make_fake_node(env_bin)
        env_override = {**env_alt, "BUTLER_NODE_BIN": str(env_bin / "node")}
        self.assertEqual(runtime.node_bin_dir(home=self.home, env=env_override), env_bin)

    def test_nvm_discovery_prefers_supported_node_24_and_26_over_v22_and_skips_unsupported_floors(self) -> None:
        env = {"HOME": str(self.home), "PATH": ""}
        nvm_v22_old = self.home / ".nvm/versions/node/v22.9.0/bin"
        nvm_v22_new = self.home / ".nvm/versions/node/v22.25.1/bin"
        nvm_v24_old = self.home / ".nvm/versions/node/v24.15.0/bin"
        nvm_v25 = self.home / ".nvm/versions/node/v25.1.0/bin"
        nvm_v26_old = self.home / ".nvm/versions/node/v26.0.9/bin"
        for bin_dir in (nvm_v22_old, nvm_v22_new, nvm_v24_old, nvm_v25, nvm_v26_old):
            _make_fake_node(bin_dir)

        # Without Tier 1 (>=24.16.0 <25 || >=26.1.0), legacy highest v22.* is selected.
        self.assertEqual(runtime.node_bin_dir(home=self.home, env=env), nvm_v22_new)

        # Adding supported v24.23.0 selects it over v22.25.1 and unsupported v24.15.0.
        nvm_v24_ok = self.home / ".nvm/versions/node/v24.23.0/bin"
        _make_fake_node(nvm_v24_ok)
        self.assertEqual(runtime.node_bin_dir(home=self.home, env=env), nvm_v24_ok)

        # Adding supported v26.12.1 selects it over v24.23.0.
        nvm_v26_ok = self.home / ".nvm/versions/node/v26.12.1/bin"
        _make_fake_node(nvm_v26_ok)
        self.assertEqual(runtime.node_bin_dir(home=self.home, env=env), nvm_v26_ok)

    def test_owner_telegram_id_precedence_and_fail_closed(self) -> None:
        empty_env = {"HOME": str(self.home)}
        self.assertIsNone(runtime.owner_telegram_id(home=self.home, env=empty_env))

        # openclaw.json single-owner fallback (strips telegram: prefix).
        oc_path = self.home / ".openclaw/openclaw.json"
        oc_path.parent.mkdir(parents=True)
        oc_path.write_text(json.dumps({
            "channels": {"telegram": {"accounts": {"butler": {"allowFrom": ["telegram:777001"]}}}}
        }))
        self.assertEqual(runtime.owner_telegram_id(home=self.home, env=empty_env), "777001")

        # Multi-owner openclaw.json is refused (fail closed) unless runtime.json or env provides one.
        oc_path.write_text(json.dumps({
            "channels": {"telegram": {"accounts": {"butler": {"allowFrom": ["777001", "777002"]}}}}
        }))
        self.assertIsNone(runtime.owner_telegram_id(home=self.home, env=empty_env))

        # runtime.json takes precedence over openclaw.json.
        cfg = self.home / ".local/share/butler-core/runtime.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"schema": 1, "owner_telegram_id": "888002"}))
        self.assertEqual(runtime.owner_telegram_id(home=self.home, env=empty_env), "888002")

        # BUTLER_OWNER_TELEGRAM_ID overrides runtime.json.
        self.assertEqual(
            runtime.owner_telegram_id(home=self.home, env={**empty_env, "BUTLER_OWNER_TELEGRAM_ID": "999003"}),
            "999003",
        )

    def test_corrupt_symlink_and_wrong_schema_runtime_json_are_ignored(self) -> None:
        cfg = self.home / "runtime.json"
        cfg.write_text("{not json")
        self.assertEqual(runtime.load_config(cfg), {})

        cfg.write_text(json.dumps({"schema": 99, "node_bin": "/bad", "owner_telegram_id": "123456"}))
        self.assertEqual(runtime.load_config(cfg), {})

        # Boolean schema: true must not match integer schema == 1.
        cfg.write_text(json.dumps({"schema": True, "node_bin": "/bad", "owner_telegram_id": "123456"}))
        self.assertEqual(runtime.load_config(cfg), {})

        real_file = self.home / "real.json"
        real_file.write_text(json.dumps({"schema": 1, "owner_telegram_id": "123456"}))
        link = self.home / "link.json"
        link.symlink_to(real_file)
        self.assertEqual(runtime.load_config(link), {})

    def test_stale_relative_or_non_string_node_bin_falls_back_and_deploy_self_heals(self) -> None:
        nvm_bin = self.home / ".nvm/versions/node/v22.30.0/bin"
        _make_fake_node(nvm_bin)
        cfg = self.home / ".local/share/butler-core/runtime.json"
        cfg.parent.mkdir(parents=True)
        env = {"HOME": str(self.home), "PATH": ""}

        # Deleted, non-executable, relative, and non-string node_bin values all fall back to NVM.
        non_exec_dir = self.home / "no-exec/bin"
        non_exec_dir.mkdir(parents=True)
        (non_exec_dir / "node").write_text("plain")
        (non_exec_dir / "node").chmod(0o644)
        for bad_value in (str(self.home / "deleted/bin"), str(non_exec_dir), "relative/bin", 123, True, []):
            cfg.write_text(json.dumps({"schema": 1, "node_bin": bad_value, "owner_telegram_id": "654321"}))
            self.assertEqual(runtime.node_bin_dir(home=self.home, env=env), nvm_bin, f"bad_value={bad_value!r}")

        # deploy.write_runtime_config() replaces a stale node_bin with the live discovered NVM path.
        cfg.write_text(json.dumps({"schema": 1, "node_bin": str(self.home / "deleted/bin"), "owner_telegram_id": "654321"}))
        spec = importlib.util.spec_from_file_location("butler_core_deploy_heal", CORE_ROOT / "deploy.py")
        deploy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(deploy)
        with mock.patch.dict(os.environ, env, clear=True):
            _, _, payload = deploy.write_runtime_config(cfg, home=self.home, openclaw_config=self.home / "missing.json")
        self.assertEqual(payload, {"schema": 1, "node_bin": str(nvm_bin), "owner_telegram_id": "654321"})

    def test_openclaw_json_null_or_non_dict_nested_fields_fail_closed(self) -> None:
        oc_path = self.home / ".openclaw/openclaw.json"
        oc_path.parent.mkdir(parents=True)
        env = {"HOME": str(self.home)}
        for payload in (
            [],
            {"channels": None},
            {"channels": {"telegram": None}},
            {"channels": {"telegram": []}},
            {"channels": {"telegram": {"accounts": None}}},
            {"channels": {"telegram": {"accounts": {"butler": None}}}},
            {"channels": {"telegram": {"accounts": {"butler": {"allowFrom": None}}}}},
        ):
            oc_path.write_text(json.dumps(payload))
            self.assertIsNone(runtime.owner_telegram_id(home=self.home, env=env), f"payload={payload!r}")

    def test_write_config_and_deploy_helper_are_atomic_and_mode_0600(self) -> None:
        nvm_bin = self.home / ".nvm/versions/node/v22.30.0/bin"
        _make_fake_node(nvm_bin)
        oc_path = self.home / ".openclaw/openclaw.json"
        oc_path.parent.mkdir(parents=True)
        oc_path.write_text(json.dumps({
            "channels": {"telegram": {"accounts": {"butler": {"allowFrom": ["654321"]}}}}
        }))

        spec = importlib.util.spec_from_file_location("butler_core_deploy_test", CORE_ROOT / "deploy.py")
        deploy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(deploy)

        target = self.home / ".local/share/butler-core/runtime.json"
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": ""}, clear=True):
            written, digest, payload = deploy.write_runtime_config(
                target, home=self.home, openclaw_config=oc_path
            )
        self.assertEqual(written, target)
        self.assertEqual(len(digest), 64)
        self.assertEqual(payload, {"schema": 1, "node_bin": str(nvm_bin), "owner_telegram_id": "654321"})
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(json.loads(target.read_text()), payload)

    def test_adapters_follow_runtime_config_for_non_default_home(self) -> None:
        cfg_bin = self.home / "node-alt/bin"
        _make_fake_node(cfg_bin)
        cfg = self.home / "custom-runtime.json"
        cfg.write_text(json.dumps({"schema": 1, "node_bin": str(cfg_bin), "owner_telegram_id": "555111"}))
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "BUTLER_RUNTIME_CONFIG": str(cfg), "PATH": "/usr/bin:/bin"}, clear=True):
            env = openclaw_adapter.environment()
            wpath = butler_adapters.worker_path(self.home)
        self.assertTrue(env["PATH"].startswith(f"{cfg_bin}:"))
        self.assertTrue(wpath.startswith(f"{cfg_bin}:"))
        self.assertIn(str(self.home / ".local/bin"), wpath)
        self.assertNotIn("v22.22.3", env["PATH"])
        self.assertNotIn("v22.22.3", wpath)


@unittest.skipUnless(shutil.which("swiftc"), "swiftc not available")
class SwiftLauncherCompatibilityTest(unittest.TestCase):
    """Compile and exercise butler-core's Swift launcher against synthetic HOME/runtime.json/NVM layouts."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._build_tmp = tempfile.TemporaryDirectory()
        cls.build_root = Path(cls._build_tmp.name).resolve()
        cls.core_binary = cls.build_root / "ButlerCore"
        subprocess.run(
            ["swiftc", "-warnings-as-errors", str(CORE_ROOT / "native/launcher.swift"), "-o", str(cls.core_binary)],
            check=True,
            capture_output=True,
            text=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._build_tmp.cleanup()

    def _run_core_launcher(self, home: Path, extra_env: dict[str, str]) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as runtime_tmp:
            rt = Path(runtime_tmp).resolve()
            app_bin = rt / "ButlerCore.app/Contents/MacOS/ButlerCore"
            app_bin.parent.mkdir(parents=True)
            shutil.copy2(self.core_binary, app_bin)
            fake_py = rt / ".venv/bin/python"
            fake_py.parent.mkdir(parents=True)
            out_file = home / "child-env.json"
            fake_py.write_text(
                "#!/bin/sh\n"
                f'printf "%s" "$PATH" > "{out_file}.path"\n'
                f'printf "%s" "$*" > "{out_file}.args"\n'
                "exit 0\n",
                encoding="utf-8",
            )
            fake_py.chmod(0o755)
            env = {"HOME": str(home), "PATH": "/usr/bin:/bin", **extra_env}
            done = subprocess.run([str(app_bin)], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(done.returncode, 0, done.stderr)
            return {
                "PATH": (home / "child-env.json.path").read_text(encoding="utf-8"),
                "args": (home / "child-env.json.args").read_text(encoding="utf-8"),
            }

    def test_core_swift_launcher_reads_runtime_json_env_override_and_nvm_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "custom-home"
            home.mkdir()
            nvm_old = home / ".nvm/versions/node/v22.9.0/bin"
            nvm_new = home / ".nvm/versions/node/v22.28.4/bin"
            _make_fake_node(nvm_old)
            _make_fake_node(nvm_new)

            # 1. No runtime.json -> dynamic NVM v22 semver fallback.
            res = self._run_core_launcher(home, {})
            self.assertTrue(res["PATH"].startswith(f"{nvm_new}:"), res["PATH"])
            self.assertIn(str(home / ".local/share/butler-core"), res["args"])

            # 2. Corrupt JSON, boolean schema: true, and stale/non-executable node_bin all fall back to NVM.
            rt_cfg = home / ".local/share/butler-core/runtime.json"
            rt_cfg.parent.mkdir(parents=True, exist_ok=True)
            rt_cfg.write_text("{corrupt")
            res = self._run_core_launcher(home, {})
            self.assertTrue(res["PATH"].startswith(f"{nvm_new}:"), res["PATH"])

            cfg_bin = home / "configured-node/bin"
            _make_fake_node(cfg_bin)
            rt_cfg.write_text(json.dumps({"schema": True, "node_bin": str(cfg_bin)}))
            res = self._run_core_launcher(home, {})
            self.assertTrue(res["PATH"].startswith(f"{nvm_new}:"), res["PATH"])

            rt_cfg.write_text(json.dumps({"schema": 1, "node_bin": str(home / "deleted-node/bin")}))
            res = self._run_core_launcher(home, {})
            self.assertTrue(res["PATH"].startswith(f"{nvm_new}:"), res["PATH"])

            # 3. Valid runtime.json -> chosen over NVM.
            rt_cfg.write_text(json.dumps({"schema": 1, "node_bin": str(cfg_bin)}))
            res = self._run_core_launcher(home, {})
            self.assertTrue(res["PATH"].startswith(f"{cfg_bin}:"), res["PATH"])

            # 4. BUTLER_RUNTIME_CONFIG (trimmed + ~-expanded) overrides default runtime.json.
            alt_bin = home / "alt-config-node/bin"
            _make_fake_node(alt_bin)
            alt_cfg = home / "alt-runtime.json"
            alt_cfg.write_text(json.dumps({"schema": 1, "node_bin": str(alt_bin)}))
            res = self._run_core_launcher(home, {"BUTLER_RUNTIME_CONFIG": "  ~/alt-runtime.json  "})
            self.assertTrue(res["PATH"].startswith(f"{alt_bin}:"), res["PATH"])

            # 5. BUTLER_NODE_BIN override (binary path normalized to bin dir) beats BUTLER_RUNTIME_CONFIG.
            override_bin = home / "env-override-node/bin"
            _make_fake_node(override_bin)
            res = self._run_core_launcher(
                home,
                {"BUTLER_RUNTIME_CONFIG": "~/alt-runtime.json", "BUTLER_NODE_BIN": str(override_bin / "node")},
            )
            self.assertTrue(res["PATH"].startswith(f"{override_bin}:"), res["PATH"])

    def test_core_swift_launcher_prefers_node_24_and_26_over_v22_and_skips_unsupported_floors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "nvm-tier-home"
            home.mkdir()
            nvm_v22 = home / ".nvm/versions/node/v22.25.1/bin"
            nvm_v24_low = home / ".nvm/versions/node/v24.15.0/bin"
            nvm_v25 = home / ".nvm/versions/node/v25.0.0/bin"
            nvm_v26_low = home / ".nvm/versions/node/v26.0.9/bin"
            for bin_dir in (nvm_v22, nvm_v24_low, nvm_v25, nvm_v26_low):
                _make_fake_node(bin_dir)

            # Unsupported 24.15 / 25.0 / 26.0 are ignored; legacy v22.25.1 is selected.
            res = self._run_core_launcher(home, {})
            self.assertTrue(res["PATH"].startswith(f"{nvm_v22}:"), res["PATH"])

            # Supported v24.23.0 beats v22.25.1 and unsupported v24.15.0.
            nvm_v24_ok = home / ".nvm/versions/node/v24.23.0/bin"
            _make_fake_node(nvm_v24_ok)
            res = self._run_core_launcher(home, {})
            self.assertTrue(res["PATH"].startswith(f"{nvm_v24_ok}:"), res["PATH"])

            # Supported v26.12.1 beats v24.23.0.
            nvm_v26_ok = home / ".nvm/versions/node/v26.12.1/bin"
            _make_fake_node(nvm_v26_ok)
            res = self._run_core_launcher(home, {})
            self.assertTrue(res["PATH"].startswith(f"{nvm_v26_ok}:"), res["PATH"])

    def test_ambient_swift_launcher_compiles_without_warnings(self) -> None:
        ambient_launcher = IMPL_ROOT / "ambient-awareness/butler_ambient/native/launcher.swift"
        out = self.build_root / "ButlerAwareness"
        done = subprocess.run(
            ["swiftc", "-warnings-as-errors", str(ambient_launcher), "-o", str(out)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(out.is_file())


class NoHardcodedEnvironmentLiteralsTest(unittest.TestCase):
    """BUG-043 regression guard: no non-test production code/config file may hard-code personal env literals."""

    CODE_SUFFIXES = {".py", ".swift", ".js", ".mjs", ".cjs", ".sh", ".zsh", ".json"}
    SKIP_DIRS = {"tests", "test", "build", ".venv", "__pycache__", "node_modules", "evidence", "output"}
    FORBIDDEN = (
        ("node_version", "v22." + "22.3"),
        ("home_path", "/Users/" + "boris"),
        ("owner_telegram_id", "25348" + "3520"),
    )

    def test_no_hardcoded_node_home_or_owner_id_in_production_sources(self) -> None:
        violations: list[str] = []
        for path in sorted(IMPL_ROOT.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(IMPL_ROOT)
            if any(part in self.SKIP_DIRS for part in rel.parts):
                continue
            if path.suffix not in self.CODE_SUFFIXES and "bin" not in rel.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                for label, token in self.FORBIDDEN:
                    if token in line:
                        violations.append(f"{rel}:{lineno} ({label}): {line.strip()}")
        self.assertEqual(violations, [], "Hard-coded environment literals found:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
