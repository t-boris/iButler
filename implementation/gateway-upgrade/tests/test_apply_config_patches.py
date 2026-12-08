"""Unit tests for implementation/gateway-upgrade/apply_config_patches.py."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import apply_config_patches


class ApplyConfigPatchesTests(unittest.TestCase):
    def _doctor_output_config(self) -> dict:
        return {
            "gateway": {"mode": "local", "port": 18789, "bind": "loopback"},
            "agents": {
                "ownership": "explicit",
                "defaults": {
                    "systemAgent": {"agentId": "tetyana-dyck"},
                    "authInheritance": {"agentId": "tetyana-dyck"},
                },
                "entries": {
                    "tetyana-dyck": {"workspace": "/tmp/ws-t"},
                    "butler": {"workspace": "/tmp/ws-b"},
                    "bamberg-news": {"workspace": "/tmp/ws-n"},
                },
            },
            "talk": {"agentId": "tetyana-dyck"},
            "bindings": [
                {"type": "route", "agentId": "tetyana-dyck", "match": {"channel": "telegram", "accountId": "tetyana-dyck"}},
                {"type": "route", "agentId": "butler", "match": {"channel": "telegram", "accountId": "butler"}},
                {"agentId": "tetyana-dyck", "match": {"channel": "whatsapp", "accountId": "default"}},
                {"agentId": "tetyana-dyck", "match": {"channel": "telegram", "accountId": "*"}},
                {"agentId": "tetyana-dyck", "match": {"channel": "whatsapp", "accountId": "*"}},
            ],
            "session": {"dmScope": "per-channel-peer", "sendPolicy": {"default": "allow", "rules": []}},
            "channels": {
                "telegram": {"enabled": True, "accounts": {"butler": {"enabled": True}, "tetyana-dyck": {"enabled": True}}},
                "whatsapp": {"enabled": True, "sendReadReceipts": True, "debounceMs": 0},
            },
            "plugins": {
                "allow": [
                    "acpx", "anthropic", "bonjour", "browser", "butler-core-bridge",
                    "canvas", "codex", "device-pair", "file-transfer", "openai",
                    "perplexity", "phone-control", "talk-voice", "telegram",
                    "webhooks", "whatsapp", "skill-workshop",
                ],
                "entries": {
                    "webhooks": {"enabled": True, "config": {"routes": {"tetyana-dyck-ci": {}}}},
                    "phone-control": {"enabled": True},
                    "whatsapp": {"enabled": True},
                },
            },
            "hooks": {"internal": {"enabled": True, "entries": {"boot-md": {"enabled": True}}}},
        }

    def test_apply_fixes_doctor_surprises_creates_backup_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg_path = state / "openclaw.json"
            cfg_path.write_text(json.dumps(self._doctor_output_config(), indent=2) + "\n", encoding="utf-8")

            before = apply_config_patches.run_check(cfg_path, openclaw_dir=state)
            self.assertFalse(before["passed"])

            applied = apply_config_patches.run_apply(cfg_path, openclaw_dir=state)
            self.assertTrue(applied["passed"], applied)
            self.assertTrue(applied["config_changed"])
            self.assertTrue(applied["backup_created"])
            self.assertTrue((state / "openclaw.json.pre-gateway-upgrade-patch.bak").is_file())
            self.assertTrue((state / "hooks/transforms/tetyana-dyck-ci.mjs").is_file())

            after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(len(after["bindings"]), 2)
            self.assertEqual(after["agents"]["defaults"]["systemAgent"], {"agentId": "butler"})
            self.assertEqual(after["agents"]["defaults"]["authInheritance"], {"agentId": "butler"})
            self.assertEqual(after["talk"]["agentId"], "butler")
            self.assertEqual(after["channels"]["telegram"]["defaultAccount"], "butler")
            self.assertFalse(after["channels"]["whatsapp"]["sendReadReceipts"])
            self.assertNotIn("debounceMs", after["channels"]["whatsapp"])
            self.assertEqual(after["messages"]["inbound"]["byChannel"]["whatsapp"], 0)
            self.assertIn({"action": "deny", "match": {"channel": "whatsapp"}}, after["session"]["sendPolicy"]["rules"])
            for retired in ("phone-control", "webhooks", "skill-workshop"):
                self.assertNotIn(retired, after["plugins"]["allow"])
            self.assertNotIn("webhooks", after["plugins"]["entries"])
            self.assertEqual(after["hooks"]["path"], "/plugins/webhooks")
            self.assertEqual(after["hooks"]["token"], "${TETYANA_DYCK_CI_SECRET}")
            self.assertEqual(after["hooks"]["allowedAgentIds"], ["tetyana-dyck"])
            self.assertTrue(after["hooks"]["internal"]["enabled"])
            self.assertEqual(after["gateway"]["trustedProxies"], ["127.0.0.1", "::1"])

            # Second apply is idempotent.
            second = apply_config_patches.run_apply(cfg_path, openclaw_dir=state)
            self.assertTrue(second["passed"])
            self.assertFalse(second["config_changed"])
            self.assertFalse(second["transform_changed"])

            # Check passes cleanly.
            self.assertTrue(apply_config_patches.run_check(cfg_path, openclaw_dir=state)["passed"])


if __name__ == "__main__":
    unittest.main()
