"""Unit tests for implementation/gateway-upgrade/version_config.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import version_config


class VersionConfigTests(unittest.TestCase):
    def _make_state(self, root: Path) -> Path:
        oc = root / "openclaw-state"
        oc.mkdir()
        (oc / "openclaw.json").write_text(json.dumps({
            "gateway": {"bind": "loopback", "auth": {"mode": "token", "token": "super-secret-gw-token-1234567890"}},
            "plugins": {
                "entries": {
                    "perplexity": {"config": {"webSearch": {"apiKey": "pplx-test-secret-key-9999999999"}}},
                },
            },
            "channels": {
                "telegram": {
                    "accounts": {
                        "butler": {"botToken": {"source": "env", "provider": "default", "id": "BUTLER_BOT_TOKEN"}},
                    },
                },
            },
            "hooks": {"enabled": True, "token": "${TETYANA_DYCK_CI_SECRET}"},
            "agents": {"defaults": {"contextTokens": 1000000}},
        }, indent=2) + "\n", encoding="utf-8")
        (oc / ".env").write_text(
            "BUTLER_BOT_TOKEN=123456789:AABBCCDDEEFFGGHHIIJJKK\n"
            "TETYANA_DYCK_CI_SECRET=webhook-secret-value-987654321\n",
            encoding="utf-8",
        )
        (oc / ".env.template").write_text("BUTLER_BOT_TOKEN=\nTETYANA_DYCK_CI_SECRET=\n", encoding="utf-8")
        (oc / "ngrok-policy.yml").write_text("on_http_request: []\n", encoding="utf-8")
        (oc / "exec-approvals.json").write_text(json.dumps({"socket": {"token": "exec-secret-123456"}}), encoding="utf-8")
        (oc / "cron").mkdir()
        (oc / "cron" / "jobs.json").write_text(json.dumps({"jobs": [{"id": "j1", "enabled": True}]}), encoding="utf-8")
        (oc / "cron" / "jobs-state.json").write_text(json.dumps({"version": 1, "jobs": {}}), encoding="utf-8")
        (oc / "cron" / "jobs.json.migrated").write_text("{}", encoding="utf-8")
        (oc / "config-journal-fingerprint.key").write_text("fingerprint-key-material", encoding="utf-8")
        (oc / "state").mkdir()
        (oc / "state" / "openclaw.sqlite").write_text("sqlite-placeholder", encoding="utf-8")
        (oc / "client").mkdir()
        (oc / "client" / "device-token.json").write_text('{"token":"abc"}', encoding="utf-8")
        (oc / "control").mkdir()
        (oc / "control" / "socket").write_text("", encoding="utf-8")
        (oc / "credentials").mkdir()
        (oc / "credentials" / "creds.json").write_text('{"noiseKey": "secret-noise-key"}', encoding="utf-8")
        return oc

    def test_sanitize_redacts_inline_secrets_and_preserves_refs_and_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oc = self._make_state(Path(tmp))
            raw = json.loads((oc / "openclaw.json").read_text(encoding="utf-8"))
            sanitized, secrets = version_config.sanitize_config_with_secrets(raw)
            self.assertEqual(sanitized["gateway"]["auth"]["token"], "<REDACTED>")
            self.assertEqual(sanitized["plugins"]["entries"]["perplexity"]["config"]["webSearch"]["apiKey"], "<REDACTED>")
            self.assertEqual(
                sanitized["channels"]["telegram"]["accounts"]["butler"]["botToken"],
                {"source": "env", "provider": "default", "id": "BUTLER_BOT_TOKEN"},
            )
            self.assertEqual(sanitized["hooks"]["token"], "${TETYANA_DYCK_CI_SECRET}")
            self.assertEqual(sanitized["agents"]["defaults"]["contextTokens"], 1000000)
            self.assertEqual(len(secrets), 2)

    def test_init_check_and_pre_commit_hook_blocks_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oc = self._make_state(Path(tmp))
            res = version_config.run_init_or_commit(oc, init_repo=True, commit=True)
            self.assertTrue(res["passed"], res)
            self.assertTrue(res["committed"])
            self.assertIn("openclaw.sanitized.json", res["tracked_files"])
            self.assertNotIn("openclaw.json", res["tracked_files"])
            self.assertNotIn(".env", res["tracked_files"])
            self.assertNotIn("exec-approvals.json", res["tracked_files"])
            self.assertNotIn("cron/jobs-state.json", res["tracked_files"])
            self.assertNotIn("cron/jobs.json.migrated", res["tracked_files"])
            self.assertNotIn("config-journal-fingerprint.key", res["tracked_files"])
            self.assertNotIn("state/openclaw.sqlite", res["tracked_files"])
            self.assertNotIn("client/device-token.json", res["tracked_files"])
            self.assertNotIn("control/socket", res["tracked_files"])

            chk = version_config.run_check(oc)
            self.assertTrue(chk["passed"], chk)
            self.assertEqual(chk["leaks"], [])

            # Modifying openclaw.json without refreshing sanitized snapshot fails --check.
            raw = json.loads((oc / "openclaw.json").read_text(encoding="utf-8"))
            raw["gateway"]["port"] = 18789
            (oc / "openclaw.json").write_text(json.dumps(raw), encoding="utf-8")
            stale = version_config.run_check(oc)
            self.assertFalse(stale["passed"])
            self.assertTrue(any("out of date" in e for e in stale["errors"]))

            # Refresh & commit makes --check green again.
            res2 = version_config.run_init_or_commit(oc, init_repo=False, commit=True)
            self.assertTrue(res2["passed"], res2)
            self.assertTrue(version_config.run_check(oc)["passed"])

            # Removing a previously tracked file migrated to SQLite (e.g. cron/jobs.json) stages deletion cleanly.
            (oc / "cron" / "jobs.json").unlink()
            res3 = version_config.run_init_or_commit(oc, init_repo=False, commit=True)
            self.assertTrue(res3["passed"], res3)
            self.assertTrue(res3["committed"])
            self.assertNotIn("cron/jobs.json", res3["tracked_files"])
            self.assertTrue(version_config.run_check(oc)["passed"])

            # Pre-commit hook must block force-adding raw openclaw.json.
            subprocess.run(["git", "-C", str(oc), "add", "-f", "openclaw.json"], check=True, capture_output=True)
            blocked = subprocess.run(
                ["git", "-C", str(oc), "commit", "-m", "should block raw config"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("BLOCKED", blocked.stderr)
            subprocess.run(["git", "-C", str(oc), "reset", "HEAD", "openclaw.json"], check=True, capture_output=True)

            # Pre-commit hook must block an inline sk- token inside a tracked file.
            (oc / "ngrok-policy.yml").write_text("secret: sk-live-1234567890abcdef\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(oc), "add", "ngrok-policy.yml"], check=True, capture_output=True)
            blocked_tok = subprocess.run(
                ["git", "-C", str(oc), "commit", "-m", "should block inline token"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(blocked_tok.returncode, 0)
            self.assertIn("BLOCKED", blocked_tok.stderr)

    def test_scan_detects_env_secret_substring_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oc = self._make_state(Path(tmp))
            (oc / "ngrok-policy.yml").write_text("leaked: webhook-secret-value-987654321\n", encoding="utf-8")
            res = version_config.run_init_or_commit(oc, init_repo=True, commit=True)
            self.assertFalse(res["passed"])
            self.assertTrue(any("TETYANA_DYCK_CI_SECRET" in x for x in res["leaks"]))


if __name__ == "__main__":
    unittest.main()
