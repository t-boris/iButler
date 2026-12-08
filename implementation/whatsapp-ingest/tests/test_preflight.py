"""Fail closed after extension updates without stopping other channels."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import subprocess


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("preflight", ROOT / "preflight.py")
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)
spec = importlib.util.spec_from_file_location("installer", ROOT / "install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class PreflightTests(unittest.TestCase):
    def run_preflight(self, *, result=0, enabled=True, receipts=False, raises=None,
                      use_2026_12_debounce=False, bindings=None):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            config = home / ".openclaw/openclaw.json"
            config.parent.mkdir()
            wa = {"enabled": enabled, "sendReadReceipts": receipts}
            data = {"channels": {"telegram": {"enabled": True}, "whatsapp": wa},
                    "session": {"sendPolicy": {"default": "allow", "rules": [
                        {"action": "deny", "match": {"channel": "whatsapp"}}]}}}
            if use_2026_12_debounce:
                data["messages"] = {"inbound": {"byChannel": {"whatsapp": 0}}}
            else:
                wa["debounceMs"] = 0
            if bindings is not None:
                data["bindings"] = bindings
            config.write_text(json.dumps(data))
            original = config.read_bytes()
            with patch.object(Path, "home", return_value=home), \
                 patch.dict("os.environ", {"OPENCLAW_STATE_DIR": "", "OPENCLAW_CONFIG_PATH": ""}, clear=False), \
                 patch.object(preflight.subprocess, "run", return_value=subprocess.CompletedProcess([], result),
                              side_effect=raises) as check:
                preflight.main()
            after = json.loads(config.read_text())
            self.assertTrue(after["channels"]["telegram"]["enabled"])
            return after["channels"]["whatsapp"]["enabled"], check.call_count, config.read_bytes() == original

    def test_valid_guards_leave_config_unchanged(self):
        self.assertEqual(self.run_preflight(), (True, 1, True))

    def test_2026_12_4_messages_inbound_debounce_accepted(self):
        self.assertEqual(self.run_preflight(use_2026_12_debounce=True), (True, 1, True))

    def test_whatsapp_binding_disables_only_whatsapp(self):
        bindings = [{"agentId": "tetyana-dyck", "match": {"channel": "whatsapp", "accountId": "default"}}]
        self.assertEqual(self.run_preflight(use_2026_12_debounce=True, bindings=bindings), (False, 1, False))

    def test_telegram_only_bindings_leave_whatsapp_enabled(self):
        bindings = [{"agentId": "butler", "match": {"channel": "telegram", "accountId": "butler"}}]
        self.assertEqual(self.run_preflight(use_2026_12_debounce=True, bindings=bindings), (True, 1, True))

    def test_missing_patch_disables_only_whatsapp(self):
        self.assertEqual(self.run_preflight(result=1), (False, 1, False))

    def test_timeout_disables_only_whatsapp(self):
        self.assertEqual(self.run_preflight(raises=subprocess.TimeoutExpired("check", 15)), (False, 1, False))

    def test_read_receipt_drift_disables_whatsapp(self):
        self.assertEqual(self.run_preflight(receipts=True), (False, 1, False))

    def test_already_disabled_skips_checks(self):
        self.assertEqual(self.run_preflight(enabled=False), (False, 0, True))

    def test_unknown_extension_layout_rejected_before_writes(self):
        with tempfile.TemporaryDirectory() as root:
            dist = Path(root)
            monitor = dist / "monitor-new.js"
            monitor.write_text("function createWebOnMessageHandler(params) { /* changed */ }")
            session = dist / "session-new.js"
            session.write_text("async function createWaSocket() { /* changed */ }")
            with self.assertRaises(ValueError):
                installer.prepare_patch(dist)
            self.assertEqual(list(dist.iterdir()), [monitor, session])
            self.assertEqual(monitor.read_text(), "function createWebOnMessageHandler(params) { /* changed */ }")

    def test_2026_12_4_setup_mjs_layout_patches_and_verifies_idempotently(self):
        with tempfile.TemporaryDirectory() as root:
            dist = Path(root) / "dist"
            setup = dist / ".setup"
            setup.mkdir(parents=True)
            monitor = setup / "monitor-ABC123.mjs"
            socket = setup / "socket-close-DEF456.mjs"
            monitor.write_text(
                'function connect(options) {\n'
                '\tconst presence = options.selfChatMode ? "unavailable" : "available";\n'
                '\treturn presence;\n'
                '}\n'
                'function createWebOnMessageHandler(params) {\n'
                '\treturn async (normalizedMsg) => {\n'
                '\t\tconst canRunDirectEarlyAudioPreflight = normalizedMsg.admission.ingress.decision === "allow";\n'
                '\t\tconst cfg = params.loadConfig?.() ?? params.cfg;\n'
                '\t\treturn cfg;\n'
                '\t};\n'
                '}\n',
                encoding="utf-8",
            )
            socket.write_text(
                'async function createWaSocket() {\n'
                '\tconst sock = make({\n'
                '\t\tmarkOnlineOnConnect: false,\n'
                '\t});\n'
                '\tsock.ev.on("creds.update", () => {});\n'
                '\treturn sock;\n'
                '}\n',
                encoding="utf-8",
            )
            patches = installer.prepare_patch(dist)
            self.assertEqual(set(patches.keys()), {monitor, socket})
            self.assertIn("await bufferWhatsAppInboxMessage(normalizedMsg);", patches[monitor])
            self.assertIn('const presence = "unavailable"; /* wa-ghost:', patches[monitor])
            self.assertIn("guardIngestOnlySocket(sock);", patches[socket])
            # Write patched files and verify second pass is idempotent.
            for path, content in patches.items():
                path.write_text(content, encoding="utf-8")
            second = installer.prepare_patch(dist)
            self.assertEqual(second, patches)

    def test_resolve_node_executable_prefers_env_then_runtime_json_then_nvm(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            nvm_old = home / ".nvm/versions/node/v22.9.0/bin"
            nvm_new = home / ".nvm/versions/node/v22.25.1/bin"
            nvm_v24_floor_fail = home / ".nvm/versions/node/v24.15.0/bin"
            nvm_v24_ok = home / ".nvm/versions/node/v24.23.0/bin"
            cfg_bin = home / "custom-node/bin"
            env_bin = home / "env-node/bin"
            for d in (nvm_old, nvm_new, nvm_v24_floor_fail, cfg_bin, env_bin):
                d.mkdir(parents=True)
                exe = d / "node"
                exe.write_text("#!/bin/sh\nexit 0\n")
                exe.chmod(0o755)
            runtime_json = home / ".local/share/butler-core/runtime.json"
            runtime_json.parent.mkdir(parents=True)
            with patch.dict("os.environ", {}, clear=True), patch.object(Path, "home", return_value=home):
                # v24.15.0 is below 24.16.0 floor so v22.25.1 wins.
                self.assertEqual(installer.resolve_node_executable(), str(nvm_new / "node"))
                # Adding v24.23.0 prefers supported Node 24 over v22.
                nvm_v24_ok.mkdir(parents=True)
                (nvm_v24_ok / "node").write_text("#!/bin/sh\nexit 0\n")
                (nvm_v24_ok / "node").chmod(0o755)
                self.assertEqual(installer.resolve_node_executable(), str(nvm_v24_ok / "node"))
                # Stale node_bin and boolean schema: true fall back to NVM.
                runtime_json.write_text(json.dumps({"schema": 1, "node_bin": str(home / "deleted/bin")}))
                self.assertEqual(installer.resolve_node_executable(), str(nvm_v24_ok / "node"))
                runtime_json.write_text(json.dumps({"schema": True, "node_bin": str(cfg_bin)}))
                self.assertEqual(installer.resolve_node_executable(), str(nvm_v24_ok / "node"))
                runtime_json.write_text(json.dumps({"schema": 1, "node_bin": str(cfg_bin)}))
                self.assertEqual(installer.resolve_node_executable(), str(cfg_bin / "node"))
            with patch.dict("os.environ", {"BUTLER_NODE_BIN": str(env_bin / "node")}, clear=True), \
                 patch.object(Path, "home", return_value=home):
                self.assertEqual(installer.resolve_node_executable(), str(env_bin / "node"))


if __name__ == "__main__":
    unittest.main()
