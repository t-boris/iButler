"""Unit tests for consolidate_and_rebind.py and verify_patches.py."""
from __future__ import annotations

import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import apply_config_patches
import consolidate_and_rebind
import verify_patches
import version_config


def _make_exe(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


class ConsolidateAndVerifyTests(unittest.TestCase):
    def _build_fixture(self, root: Path) -> dict[str, Path]:
        oc_dir = root / "state"
        oc_root = root / "homebrew/lib/node_modules/openclaw"
        bin_dir = root / "homebrew/bin"
        nvm_root = root / "nvm/versions/node"
        bridge_dir = oc_dir / "tools/butler-core/bridge"
        wa_dist = oc_dir / "extensions/whatsapp/dist"
        wa_setup = wa_dist / ".setup"
        ngrok_repo = root / "repo-ngrok-policy.yml"

        oc_dir.mkdir(parents=True)
        oc_root.mkdir(parents=True)
        bin_dir.mkdir(parents=True)
        bridge_dir.mkdir(parents=True)
        wa_setup.mkdir(parents=True)

        (oc_root / "package.json").write_text(json.dumps({"name": "openclaw", "version": "2026.12.4"}), encoding="utf-8")
        _make_exe(oc_root / "openclaw.mjs")
        _make_exe(oc_root / "dist/index.js")
        (bin_dir / "openclaw").symlink_to(oc_root / "openclaw.mjs")

        # Skill targets
        browser_skill = oc_root / "dist/extensions/browser/skills/browser-automation"
        browser_skill.mkdir(parents=True)
        (browser_skill / "SKILL.md").write_text("# browser-automation\n", encoding="utf-8")
        acp_skill = oc_dir / "npm/node_modules/@openclaw/acpx/skills/acp-router"
        acp_skill.mkdir(parents=True)
        (acp_skill / "SKILL.md").write_text("# acp-router\n", encoding="utf-8")

        # Codex plugin version >= 0.162.1
        codex_pkg = oc_dir / "npm/node_modules/@openclaw/codex/node_modules/@openai/codex/package.json"
        codex_pkg.parent.mkdir(parents=True)
        codex_pkg.write_text(json.dumps({"name": "@openai/codex", "version": "0.174.0"}), encoding="utf-8")

        # NVM nodes: v22.22.3 with duplicate openclaw + v24.23.0 without duplicate
        _make_exe(nvm_root / "v22.22.3/bin/node")
        dup_pkg = nvm_root / "v22.22.3/lib/node_modules/openclaw"
        dup_pkg.mkdir(parents=True)
        (dup_pkg / "package.json").write_text(json.dumps({"version": "2026.5.26"}), encoding="utf-8")
        (nvm_root / "v22.22.3/bin/openclaw").symlink_to(dup_pkg / "openclaw.mjs")
        node24 = _make_exe(nvm_root / "v24.23.0/bin/node")

        # ngrok policy
        ngrok_repo.write_text("on_http_request: []\n", encoding="utf-8")
        (oc_dir / "ngrok-policy.yml").write_text("on_http_request: []\n", encoding="utf-8")

        # openclaw.json
        (oc_dir / "openclaw.json").write_text(json.dumps({
            "gateway": {"bind": "loopback", "port": 18789},
            "agents": {"entries": {"butler": {}, "tetyana-dyck": {}}},
            "channels": {"telegram": {"accounts": {"butler": {}}}, "whatsapp": {"enabled": True, "sendReadReceipts": False}},
            "bindings": [{"agentId": "butler", "match": {"channel": "telegram", "accountId": "butler"}}],
            "plugins": {"allow": ["acpx", "butler-core-bridge", "codex", "telegram", "whatsapp"], "entries": {}},
        }, indent=2) + "\n", encoding="utf-8")

        # WhatsApp 2026.12.4 dist/.setup layout (unpatched initially)
        (wa_setup / "monitor-TEST.mjs").write_text(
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
        (wa_setup / "socket-close-TEST.mjs").write_text(
            'async function createWaSocket() {\n'
            '\tconst sock = make({\n'
            '\t\tmarkOnlineOnConnect: false,\n'
            '\t});\n'
            '\tsock.ev.on("creds.update", () => {});\n'
            '\treturn sock;\n'
            '}\n',
            encoding="utf-8",
        )

        return {
            "oc_dir": oc_dir,
            "oc_root": oc_root,
            "bin_dir": bin_dir,
            "nvm_root": nvm_root,
            "bridge_dir": bridge_dir,
            "wa_dist": wa_dist,
            "node24": node24,
            "ngrok_repo": ngrok_repo,
        }

    def test_consolidate_rebind_and_full_verify_patches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = self._build_fixture(Path(tmp))
            wa_src = ROOT.parent / "whatsapp-ingest"

            # Before consolidation: duplicate NVM install fails check.
            before = consolidate_and_rebind.run_consolidate(
                openclaw_dir=fx["oc_dir"],
                openclaw_root=fx["oc_root"],
                whatsapp_ingest_src=wa_src,
                bridge_dir=fx["bridge_dir"],
                nvm_root=fx["nvm_root"],
                node_bin=fx["node24"],
                apply_changes=False,
                scan_bin_dirs=[fx["bin_dir"]],
            )
            self.assertFalse(before["passed"])

            # Apply consolidation + remove NVM duplicate (while leaving NVM node binary intact!).
            applied = consolidate_and_rebind.run_consolidate(
                openclaw_dir=fx["oc_dir"],
                openclaw_root=fx["oc_root"],
                whatsapp_ingest_src=wa_src,
                bridge_dir=fx["bridge_dir"],
                nvm_root=fx["nvm_root"],
                node_bin=fx["node24"],
                apply_changes=True,
                remove_nvm_dups=True,
                scan_bin_dirs=[fx["bin_dir"]],
            )
            self.assertTrue(applied["passed"], applied)
            self.assertTrue((fx["nvm_root"] / "v22.22.3/bin/node").is_file())
            self.assertFalse((fx["nvm_root"] / "v22.22.3/bin/openclaw").exists())
            wrapper = fx["oc_dir"] / "wrappers/gateway-preflight-wrapper.sh"
            self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode), 0o700)
            self.assertIn("preflight.py", wrapper.read_text(encoding="utf-8"))

            # Patch WhatsApp extension, apply config patches, and commit config VCS.
            import importlib.util
            spec = importlib.util.spec_from_file_location("wa_install_mod", wa_src / "install.py")
            wa_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(wa_mod)
            patches = wa_mod.prepare_patch(fx["wa_dist"])
            for p, content in patches.items():
                p.write_text(content, encoding="utf-8")
            (fx["wa_dist"] / ".setup/butler-ingest-only.mjs").write_bytes((wa_src / "lib/ingest-only.mjs").read_bytes())
            (fx["wa_dist"] / ".setup/write-inbox.py").write_bytes((wa_src / "lib/write-inbox.py").read_bytes())

            self.assertTrue(apply_config_patches.run_apply(fx["oc_dir"] / "openclaw.json", openclaw_dir=fx["oc_dir"])["passed"])
            self.assertTrue(version_config.run_init_or_commit(fx["oc_dir"], init_repo=True, commit=True)["passed"])

            verified = verify_patches.run_verify(
                openclaw_dir=fx["oc_dir"],
                openclaw_root=fx["oc_root"],
                expected_version="2026.12.4",
                whatsapp_dist=fx["wa_dist"],
                whatsapp_ingest_src=wa_src,
                bridge_dir=fx["bridge_dir"],
                nvm_root=fx["nvm_root"],
                node_bin=fx["node24"],
                repo_ngrok_policy=fx["ngrok_repo"],
                scan_bin_dirs=[fx["bin_dir"]],
            )
            self.assertTrue(verified["passed"], verified)

            # OpenClaw 2026.12+ manages per-generation acpx skill paths under npm/projects/; verify accepted.
            gen_acp = fx["oc_dir"] / "npm/projects/openclaw-acpx-deadbeef__openclaw-generation__g-1234/node_modules/@openclaw/acpx/skills/acp-router"
            gen_acp.mkdir(parents=True)
            (gen_acp / "SKILL.md").write_text("# acp-router gen\n", encoding="utf-8")
            link = fx["oc_dir"] / "plugin-skills/acp-router"
            link.unlink()
            link.symlink_to(gen_acp)
            gen_chk = consolidate_and_rebind.check_plugin_skills(fx["oc_dir"], fx["oc_root"])
            self.assertTrue(gen_chk["passed"], gen_chk)


if __name__ == "__main__":
    unittest.main()
