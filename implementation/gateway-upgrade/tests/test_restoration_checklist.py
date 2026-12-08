"""Unit tests for implementation/gateway-upgrade/restoration_checklist.py."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import restoration_checklist


class RestorationChecklistTests(unittest.TestCase):
    def _fake_runner(self, *, webhook_status: int = 204, version_out: str = "OpenClaw 2026.12.4 (ba32dcf)"):
        def _run(cmd, **kwargs):
            joined = " ".join(str(x) for x in cmd)
            if "channels status --json" in joined:
                payload = {
                    "channelAccounts": {
                        "telegram": [
                            {"accountId": "butler", "enabled": True, "configured": True, "running": True, "connected": True, "lastError": None},
                            {"accountId": "tetyana-dyck", "enabled": True, "configured": True, "running": True, "connected": True, "lastError": None},
                        ],
                        "whatsapp": [
                            {"accountId": "default", "enabled": True, "linked": True, "running": True, "connected": True, "lastError": None, "healthState": "healthy"},
                        ],
                    }
                }
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            if "cron list --json" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"jobs": [{"id": "j1"}]}), stderr="")
            if "doctor" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"core": "0.21.0", "bridge": {"version": "0.1.1", "seen_age_s": 5}, "alarms": []}), stderr="")
            if "--version" in joined and "openclaw" in str(cmd[0]):
                return subprocess.CompletedProcess(cmd, 0, stdout=version_out, stderr="")
            if "--version" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="tool 1.0.0", stderr="")
            if "curl" in str(cmd[0]):
                return subprocess.CompletedProcess(cmd, 0, stdout=f"\n{webhook_status}", stderr="")
            if "verify_exposure.py" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="ok GET / -> 404\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return _run

    def test_baseline_and_budget_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            oc_dir = root / "openclaw"
            (oc_dir / "cron").mkdir(parents=True)
            (oc_dir / "cron/jobs.json").write_text(json.dumps({"jobs": [{"id": "j1", "enabled": True}]}), encoding="utf-8")
            (oc_dir / "cron/jobs-state.json").write_text(json.dumps({"jobs": {}}), encoding="utf-8")
            (oc_dir / ".env").write_text("TETYANA_DYCK_CI_SECRET=test-webhook-secret-999\n", encoding="utf-8")
            (oc_dir / "openclaw.json").write_text(json.dumps({
                "channels": {"whatsapp": {"enabled": True, "sendReadReceipts": False}},
                "session": {"sendPolicy": {"rules": [{"action": "deny", "match": {"channel": "whatsapp"}}]}},
                "bindings": [{"agentId": "butler", "match": {"channel": "telegram", "accountId": "butler"}}],
            }), encoding="utf-8")
            core_bin = oc_dir / "tools/butler-core/bin/butler-core"
            core_bin.parent.mkdir(parents=True)
            core_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            core_bin.chmod(0o755)
            codex_bin = root / "codex"
            claude_bin = root / "claude"
            for exe in (codex_bin, claude_bin):
                exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                exe.chmod(0o755)
            (oc_dir / "workspace-butler/config").mkdir(parents=True)
            (oc_dir / "workspace-butler/config/ai-settings.json").write_text(
                json.dumps({"executables": {"codex": str(codex_bin), "claude": str(claude_bin)}}),
                encoding="utf-8",
            )
            exposure = root / "verify_exposure.py"
            exposure.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

            with mock.patch.object(
                restoration_checklist.verify_patches,
                "check_whatsapp_patch",
                return_value={"name": "whatsapp_passive_and_ghost_patch", "passed": True, "detail": "ok"},
            ):
                # Within 30-min budget (600s <= 1800s)
                ok_res = restoration_checklist.run_checklist(
                    mode="baseline",
                    expected_version="2026.12.4",
                    openclaw_dir=oc_dir,
                    ngrok_url="https://example.ngrok-free.dev",
                    shutdown_ts=1000.0,
                    budget_seconds=1800.0,
                    butler_core_bin=core_bin,
                    verify_exposure_script=exposure,
                    runner=self._fake_runner(),
                    clock=lambda: 1600.0,
                )
                self.assertTrue(ok_res["passed"], ok_res)
                self.assertTrue(ok_res["within_budget"])
                self.assertEqual(ok_res["elapsed_seconds"], 600.0)

                # Over 30-min budget (1900s > 1800s) MUST fail
                over_res = restoration_checklist.run_checklist(
                    mode="baseline",
                    expected_version="2026.12.4",
                    openclaw_dir=oc_dir,
                    ngrok_url="https://example.ngrok-free.dev",
                    shutdown_ts=1000.0,
                    budget_seconds=1800.0,
                    butler_core_bin=core_bin,
                    verify_exposure_script=exposure,
                    runner=self._fake_runner(),
                    clock=lambda: 2900.0,
                )
                self.assertFalse(over_res["passed"])
                self.assertFalse(over_res["within_budget"])

                # Webhook returning 404 MUST fail
                wh_fail = restoration_checklist.run_checklist(
                    mode="baseline",
                    expected_version="2026.12.4",
                    openclaw_dir=oc_dir,
                    ngrok_url="https://example.ngrok-free.dev",
                    butler_core_bin=core_bin,
                    verify_exposure_script=exposure,
                    runner=self._fake_runner(webhook_status=404),
                    clock=lambda: 1600.0,
                )
                self.assertFalse(wh_fail["passed"])

    def test_sqlite_cron_store_supported_when_jobs_json_migrated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            oc_dir = root / "openclaw"
            (oc_dir / "state").mkdir(parents=True)
            db = oc_dir / "state" / "openclaw.sqlite"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE cron_jobs (job_id TEXT PRIMARY KEY, enabled INTEGER, state_json TEXT)")
            conn.execute(
                "INSERT INTO cron_jobs (job_id, enabled, state_json) VALUES (?, ?, ?)",
                ("job-1", 1, json.dumps({"runningAtMs": None})),
            )
            conn.commit()
            conn.close()

            res = restoration_checklist.check_cron_dispatch(
                openclaw_bin=Path("/opt/homebrew/bin/openclaw"),
                node_bin=None,
                openclaw_dir=oc_dir,
                runner=self._fake_runner(),
            )
            self.assertTrue(res["passed"], res)
            self.assertEqual(res["meta"]["store"], "sqlite")
            self.assertEqual(res["meta"]["enabled"], 1)
            self.assertEqual(res["meta"]["running"], [])


if __name__ == "__main__":
    unittest.main()
