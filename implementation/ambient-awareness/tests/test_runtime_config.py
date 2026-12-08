"""BUG-043: ambient-awareness shared runtime config and owner Telegram id resolution."""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from butler_ambient import owner_request, runtime_config
from butler_ambient.delivery import Telegram


class AmbientRuntimeConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "ambient-home"
        self.home.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_owner_id_fails_closed_when_unconfigured(self) -> None:
        with patch.dict(os.environ, {"HOME": str(self.home)}, clear=True), \
             patch.object(Path, "home", return_value=self.home):
            with self.assertRaises(ValueError):
                owner_request.owner_id()
            with self.assertRaises(ValueError):
                Telegram("900001").send_image(self.home / "a.jpg", "cap")

    def test_owner_request_uses_alternate_runtime_json_and_env_override(self) -> None:
        cfg = self.home / "alt-runtime.json"
        cfg.write_text(json.dumps({"schema": 1, "owner_telegram_id": "812345"}))
        sessions_root = self.home / "sessions"
        sessions_root.mkdir()
        now = 1792700000.0
        session_file = sessions_root / "s.jsonl"
        session_file.write_text(json.dumps({
            "id": "m1",
            "timestamp": dt.datetime.fromtimestamp(now - 5, dt.timezone.utc).isoformat(),
            "message": {"role": "user", "sourceChannel": "telegram", "content": "Покажи экран"},
        }) + "\n")
        record = {
            "deliveryContext": {"channel": "telegram", "to": "telegram:812345", "accountId": "butler"},
            "origin": {"from": "telegram:812345", "to": "telegram:812345", "chatType": "direct", "accountId": "butler"},
            "sessionFile": str(session_file),
        }
        (sessions_root / "sessions.json").write_text(json.dumps({"agent:butler:telegram:direct:812345": record}))

        with patch.dict(os.environ, {"HOME": str(self.home), "BUTLER_RUNTIME_CONFIG": str(cfg)}, clear=True), \
             patch.object(Path, "home", return_value=self.home):
            self.assertEqual(owner_request.owner_id(), "812345")
            self.assertEqual(owner_request.session_key(), "agent:butler:telegram:direct:812345")
            self.assertEqual(owner_request.latest(sessions_root, now)["id"], "telegram:m1")

        # Switching owner via env rejects the previous owner's session.
        with patch.dict(os.environ, {"HOME": str(self.home), "BUTLER_RUNTIME_CONFIG": str(cfg),
                                     "BUTLER_OWNER_TELEGRAM_ID": "999999"}, clear=True), \
             patch.object(Path, "home", return_value=self.home):
            self.assertEqual(owner_request.owner_id(), "999999")
            with self.assertRaises(ValueError):
                owner_request.latest(sessions_root, now)

    def test_node_executable_uses_runtime_json_and_nvm_semver_fallback(self) -> None:
        nvm_old = self.home / ".nvm/versions/node/v22.8.0/bin"
        nvm_new = self.home / ".nvm/versions/node/v22.24.0/bin"
        for d in (nvm_old, nvm_new):
            d.mkdir(parents=True)
            exe = d / "node"
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o755)
        self.assertEqual(runtime_config.node_executable(home=self.home, env={"HOME": str(self.home), "PATH": ""}),
                         nvm_new / "node")

        cfg = self.home / ".local/share/butler-core/runtime.json"
        cfg.parent.mkdir(parents=True)
        alt = self.home / "custom-node/bin"
        alt.mkdir(parents=True)
        # Stale/non-executable runtime.json node_bin falls back to NVM v22 instead of returning a dead path.
        cfg.write_text(json.dumps({"schema": 1, "node_bin": str(alt)}))
        self.assertEqual(runtime_config.node_executable(home=self.home, env={"HOME": str(self.home), "PATH": ""}),
                         nvm_new / "node")
        # Once alt/node is executable (and schema is integer 1, not bool True), runtime.json is selected.
        alt_exe = alt / "node"
        alt_exe.write_text("#!/bin/sh\nexit 0\n")
        alt_exe.chmod(0o755)
        cfg.write_text(json.dumps({"schema": True, "node_bin": str(alt)}))
        self.assertEqual(runtime_config.node_executable(home=self.home, env={"HOME": str(self.home), "PATH": ""}),
                         nvm_new / "node")
        cfg.write_text(json.dumps({"schema": 1, "node_bin": str(alt)}))
        self.assertEqual(runtime_config.node_executable(home=self.home, env={"HOME": str(self.home), "PATH": ""}),
                         alt_exe)

    def test_nvm_discovery_prefers_supported_node_24_and_26_over_v22_and_skips_unsupported_floors(self) -> None:
        env = {"HOME": str(self.home), "PATH": ""}
        nvm_v22_old = self.home / ".nvm/versions/node/v22.9.0/bin"
        nvm_v22_new = self.home / ".nvm/versions/node/v22.25.1/bin"
        nvm_v24_low = self.home / ".nvm/versions/node/v24.15.0/bin"
        nvm_v25 = self.home / ".nvm/versions/node/v25.0.0/bin"
        nvm_v26_low = self.home / ".nvm/versions/node/v26.0.9/bin"
        for d in (nvm_v22_old, nvm_v22_new, nvm_v24_low, nvm_v25, nvm_v26_low):
            d.mkdir(parents=True)
            exe = d / "node"
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o755)

        self.assertEqual(runtime_config.node_bin_dir(home=self.home, env=env), nvm_v22_new)

        nvm_v24_ok = self.home / ".nvm/versions/node/v24.23.0/bin"
        nvm_v24_ok.mkdir(parents=True)
        (nvm_v24_ok / "node").write_text("#!/bin/sh\nexit 0\n")
        (nvm_v24_ok / "node").chmod(0o755)
        self.assertEqual(runtime_config.node_bin_dir(home=self.home, env=env), nvm_v24_ok)

        nvm_v26_ok = self.home / ".nvm/versions/node/v26.12.1/bin"
        nvm_v26_ok.mkdir(parents=True)
        (nvm_v26_ok / "node").write_text("#!/bin/sh\nexit 0\n")
        (nvm_v26_ok / "node").chmod(0o755)
        self.assertEqual(runtime_config.node_bin_dir(home=self.home, env=env), nvm_v26_ok)

    def test_openclaw_json_null_nested_fields_fail_closed(self) -> None:
        oc = self.home / ".openclaw/openclaw.json"
        oc.parent.mkdir(parents=True)
        for payload in ({"channels": None}, {"channels": {"telegram": {"accounts": None}}}, []):
            oc.write_text(json.dumps(payload))
            self.assertIsNone(runtime_config.owner_telegram_id(home=self.home, env={"HOME": str(self.home)}))


if __name__ == "__main__":
    unittest.main()
