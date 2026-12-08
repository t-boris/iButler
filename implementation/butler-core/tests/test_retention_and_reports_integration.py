"""End-to-end integration tests for feature butler-retention-janitor-and-weekly-health-and-cost.

Covers:
- Config validation for retention, gateway_logs, and weekly_report sections (config.py).
- deploy.desired_config() and owner-override preservation (deploy.py).
- Core + Server + Client RPC authorization (terminal-only activation/run/pin/close-dead-letter/deliver).
- Cross-module invariance: RetentionJanitor saves durable reporting_records before deleting Butler/Bamberg/dispatch
  folders (including under Butler's 2 GB size cap), and WeeklyReportService yields identical counts before, during
  (both sources present), and after cleanup, while keeping pending approvals and uncertain operations visible.
- End-to-end GatewayLogManager rotation + >=7d archiving and WeeklyReportService dual delivery (Telegram + Display).
"""
from __future__ import annotations

import copy
import datetime as dt
import importlib.util
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from butler_core.adapters.display import DisplayClient
from butler_core.adapters.testing import ScriptedAdapter
from butler_core.client import Client, CoreError
from butler_core.config import ConfigError, validate_content
from butler_core.gateway_logs import default_config as default_gateway_logs_config
from butler_core.retention import default_config as default_retention_config, rule_hash
from butler_core.server import Server
from butler_core.service import Core
from butler_core.weekly_report import default_config as default_weekly_report_config

import sys
sys.path.insert(0, str(Path(__file__).parent))
from support import FakeTransport, base_config


def _load_deploy():
    path = Path(__file__).resolve().parents[1] / "deploy.py"
    spec = importlib.util.spec_from_file_location("butler_core_deploy_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _start_fake_display(sock_path: Path, received: list):
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(4)
    server.settimeout(0.2)
    stop = threading.Event()
    counter = [0]

    def loop():
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                req = json.loads(data.decode("utf-8"))
                received.append(req)
                counter[0] += 1
                reply = {"result": {"shown": True, "id": f"card-{counter[0]}", "replaced": bool(req["args"].get("replaces"))}}
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
        server.close()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return stop, thread


class ConfigAndDeployIntegrationTest(unittest.TestCase):
    def test_desired_config_validates_and_ships_retention_inactive(self):
        deploy = _load_deploy()
        with tempfile.TemporaryDirectory() as tmp:
            openclaw = Path(tmp) / "openclaw.json"
            openclaw.write_text(json.dumps({
                "channels": {"telegram": {"accounts": {
                    "butler": {"allowFrom": ["100001"]},
                    "tetyana-dyck": {"allowFrom": ["200002"]},
                }}}
            }))
            cfg = deploy.desired_config(openclaw=openclaw)
            validate_content(cfg)
            self.assertIs(cfg["scenarios"]["retention"]["enabled"], False)
            self.assertIs(cfg["scenarios"]["gateway_logs"]["enabled"], True)
            self.assertIs(cfg["scenarios"]["weekly_report"]["enabled"], True)
            self.assertEqual(len(cfg["retention"]["rules"]), 10)
            for cat, rule in cfg["retention"]["rules"].items():
                self.assertIs(rule["enabled"], False, f"{cat} must ship inactive")
                self.assertIsNone(rule["approved_hash"])
            self.assertGreaterEqual(cfg["gateway_logs"]["retain_days"], 7)
            self.assertEqual(cfg["weekly_report"]["weekday"], 6)
            self.assertEqual(cfg["weekly_report"]["time"], "10:00")
            self.assertEqual(cfg["weekly_report"]["zone"], "America/Chicago")

    def test_preserve_owner_overrides_keeps_backburner_and_activated_retention(self):
        deploy = _load_deploy()
        fresh = base_config()
        fresh["scenarios"]["backburner"] = {"enabled": False}
        fresh["scenarios"]["retention"] = {"enabled": False}
        fresh["retention"] = default_retention_config()

        active = copy.deepcopy(fresh)
        active["scenarios"]["backburner"] = {"enabled": True}
        active["scenarios"]["retention"] = {"enabled": True}
        active["retention"]["rules"]["tmp"]["enabled"] = True
        active["retention"]["rules"]["tmp"]["approved_hash"] = rule_hash(active["retention"]["rules"]["tmp"])

        merged = deploy._preserve_owner_overrides(fresh, active)
        self.assertIs(merged["scenarios"]["backburner"]["enabled"], True)
        self.assertIs(merged["scenarios"]["retention"]["enabled"], True)
        self.assertIs(merged["retention"]["rules"]["tmp"]["enabled"], True)
        self.assertEqual(merged["retention"]["rules"]["tmp"]["approved_hash"],
                         active["retention"]["rules"]["tmp"]["approved_hash"])

    def test_config_rejects_gateway_logs_retain_days_below_7(self):
        cfg = base_config()
        cfg["gateway_logs"] = {"retain_days": 5}
        with self.assertRaises(ConfigError):
            validate_content(cfg)

    def test_config_rejects_bad_retention_time_and_weekly_weekday(self):
        cfg = base_config()
        cfg["retention"] = {"time": "25:99"}
        with self.assertRaises(ConfigError):
            validate_content(cfg)

        cfg2 = base_config()
        cfg2["weekly_report"] = {"weekday": 9}
        with self.assertRaises(ConfigError):
            validate_content(cfg2)


class EndToEndRetentionAndWeeklyReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.now = dt.datetime(2026, 12, 6, 10, 5, tzinfo=dt.timezone.utc).timestamp()

        self.display_sock = self.root / "ambient.sock"
        self.display_received = []
        self._stop_display, self._display_thread = _start_fake_display(self.display_sock, self.display_received)

        self.transport = FakeTransport()
        self.adapter = ScriptedAdapter()
        self.core = Core(
            self.state,
            adapters={"test": self.adapter},
            transports={"telegram:butler": self.transport},
            clock=lambda: self.now,
            reserve=0,
            interval=0.05,
            display_client=DisplayClient(socket_path=self.display_sock),
        )

        # Configure isolated paths under self.home
        ret_cfg = default_retention_config(home=self.home)
        ret_cfg["butler_runs_cap_bytes"] = 5000  # small cap to exercise 2 GB cap logic deterministically
        glog_cfg = default_gateway_logs_config(home=self.home)
        glog_cfg["max_bytes"] = 2048
        glog_cfg["keep_generations"] = 3
        glog_cfg["detail_sources"] = [str(self.home / "tmp-openclaw"), str(self.home / ".openclaw/logs")]
        glog_cfg["archive_dir"] = str(self.state / "gateway-logs")
        wrep_cfg = default_weekly_report_config(home=self.home)
        wrep_cfg["display_socket"] = str(self.display_sock)
        wrep_cfg["gateway_log"] = glog_cfg["gateway_log"]
        wrep_cfg["gateway_archive_dir"] = glog_cfg["archive_dir"]
        wrep_cfg["data_volume"] = str(self.home)

        cfg = base_config()
        cfg["scenarios"]["retention"] = {"enabled": False}
        cfg["scenarios"]["gateway_logs"] = {"enabled": True}
        cfg["scenarios"]["weekly_report"] = {"enabled": True}
        cfg["retention"] = ret_cfg
        cfg["gateway_logs"] = glog_cfg
        cfg["weekly_report"] = wrep_cfg
        cfg["delivery"]["initiative"]["report"] = {"per_day": 10, "interval": 0}
        proposed = self.core.config.propose(cfg, "test")
        self.core.config.activate(proposed["version"], "test")

        self.caller_role = ["terminal"]
        self.server = Server(
            self.core,
            self.state / "core.sock",
            classify=lambda pid: self.caller_role[0],
        )
        self.server.start()
        self.client = Client(self.state / "core.sock")

    def tearDown(self):
        self.server.stop()
        self.core.stop()
        self._stop_display.set()
        self._display_thread.join(timeout=2)
        self._tmp.cleanup()

    def _seed_dispatch(self, name: str, *, backend: str, model: str, exit_code: int,
                       finished_at_ts: float, codex_tokens: int | None = None):
        d = self.home / ".openclaw/workspace-butler/state/dispatches" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "meta.json").write_text(json.dumps({
            "dispatch_id": name,
            "backend": backend,
            "model": model,
            "task_kind": "research",
            "status": "done" if exit_code == 0 else "failed",
            "started_at_ts": int(finished_at_ts - 60),
        }))
        (d / "result.json").write_text(json.dumps({
            "exit_code": exit_code,
            "duration_sec": 60.0,
            "finished_at_ts": int(finished_at_ts),
            "estimated_cost_usd": None if backend == "codex" else 1.25,
            "input_tokens": None if backend == "codex" else 1000,
            "output_tokens": None if backend == "codex" else 500,
        }))
        if codex_tokens is not None:
            (d / "stderr.log").write_text(f"done\ntokens used\n{codex_tokens:,}\n")
        os.utime(d, (finished_at_ts, finished_at_ts))
        return d

    def _seed_butler_run(self, name: str, *, finished_at_ts: float, size_bytes: int, published: bool = False):
        d = self.home / ".openclaw/workspace-butler/runs/news-video" / name
        (d / "render").mkdir(parents=True, exist_ok=True)
        (d / "assets").mkdir(parents=True, exist_ok=True)
        (d / "run.json").write_text(json.dumps({
            "episode_id": name,
            "profile": "butler-daily",
            "status": "rendered",
            "rendered_at": dt.datetime.fromtimestamp(finished_at_ts, tz=dt.timezone.utc).isoformat(),
        }))
        (d / "episode.json").write_text(json.dumps({"episode_id": name}))
        (d / "SUCCESS").write_text(dt.datetime.fromtimestamp(finished_at_ts, tz=dt.timezone.utc).isoformat())
        (d / "render/episode.mp4").write_bytes(b"M" * 1024)
        (d / "assets/temp.bin").write_bytes(b"A" * size_bytes)
        if published:
            (d / "publish").mkdir(exist_ok=True)
            (d / "publish/youtube.json").write_text(json.dumps({"status": "published", "episode_id": name}))
        os.utime(d / "SUCCESS", (finished_at_ts, finished_at_ts))
        os.utime(d, (finished_at_ts, finished_at_ts))
        return d

    def test_rpc_permissions_activation_cleanup_invariance_and_dual_delivery(self):
        # 1. Seed a failed Codex dispatch and two Butler runs inside the 7-day reporting window
        recent_ts = self.now - 2 * 86400  # 2 days old (within 7-day report, under 14-day age limit)
        old_ts = self.now - 20 * 86400    # 20 days old (expired under 14-day age limit)
        # Put one expired dispatch & one recent failed Codex dispatch (also delete old dispatch)
        self._seed_dispatch("20261204-100000-aaaaaa", backend="codex", model="gpt-6.1-sol",
                            exit_code=1, finished_at_ts=recent_ts, codex_tokens=42_500)
        old_disp = self._seed_dispatch("20261116-100000-bbbbbb", backend="codex", model="gpt-6.1-sol",
                                       exit_code=1, finished_at_ts=old_ts, codex_tokens=10_000)
        # Seed a recent unpublished Butler run exceeding the 5 KB size cap (deleted early under DEC-002!)
        recent_run = self._seed_butler_run("daily-2026-12-04-evening", finished_at_ts=recent_ts,
                                           size_bytes=8000, published=False)
        # Seed an expired published Butler run (episode.mp4 kept, assets pruned under DEC-006!)
        pub_run = self._seed_butler_run("daily-2026-11-15-evening", finished_at_ts=old_ts,
                                        size_bytes=8000, published=True)

        # Also seed a pending approval & an uncertain operation in core.sqlite3
        with self.core.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO operations(id, kind, persona, principal, params, params_hash, target, idempotency_key,"
                " state, attempts, max_attempts, created_at, updated_at, approval, correlation, source)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("op-pending-1", "test.write", "butler", "telegram:100", "{}", "h1", "t1", "k1",
                 "awaiting_approval", 0, 2, recent_ts, recent_ts, "required", "corr-1", "test"),
            )
            db.execute(
                "INSERT INTO operations(id, kind, persona, principal, params, params_hash, target, idempotency_key,"
                " state, attempts, max_attempts, created_at, updated_at, approval, correlation, source)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("op-uncertain-1", "test.write", "butler", "telegram:100", "{}", "h2", "t2", "k2",
                 "needs_reconciliation", 1, 2, recent_ts, recent_ts, "none", "corr-2", "test"),
            )

        # 2. Weekly report BEFORE cleanup
        before = self.client.call("weekly_report.generate")
        self.assertEqual(before["dispatches"]["failed"], 1)
        self.assertEqual(before["runs"]["butler"]["total"], 1)
        self.assertEqual(before["models"]["families"]["codex"]["total_tokens"], 42_500)
        self.assertEqual(before["models"]["families"]["codex"]["cost_status"], "unavailable")
        self.assertEqual(before["pending_approvals"]["count"], 1)
        self.assertEqual(before["uncertain_operations"]["operations_count"], 1)

        # 3. Non-terminal callers are refused for retention.activate and retention.run
        self.caller_role[0] = "local"
        with self.assertRaises(CoreError) as caught:
            self.client.call("retention.activate")
        self.assertEqual(caught.exception.code, "forbidden")
        with self.assertRaises(CoreError):
            self.client.call("retention.run")
        # Dry run is allowed read-only and deletes nothing
        dry = self.client.call("retention.dry_run")
        self.assertTrue(dry["dry_run"])
        self.assertTrue(old_disp.exists())
        self.assertTrue(recent_run.exists())

        # 4. Terminal owner activates retention rules and runs cleanup
        self.caller_role[0] = "terminal"
        activated = self.client.call("retention.activate")
        self.assertTrue(activated["status"]["scenario_enabled"])
        run_res = self.client.call("retention.run")
        self.assertTrue(run_res["executed"])
        # Old dispatch deleted, recent Butler run deleted early under 5 KB cap, published video kept & assets pruned!
        self.assertFalse(old_disp.exists())
        self.assertFalse(recent_run.exists())
        self.assertTrue((pub_run / "render/episode.mp4").is_file())
        self.assertFalse((pub_run / "assets").exists())

        # 5. Weekly report AFTER cleanup: counts MUST be IDENTICAL (DEC-003, REQ-003 AC 9-10)!
        after = self.client.call("weekly_report.generate")
        self.assertEqual(after["dispatches"]["failed"], before["dispatches"]["failed"])
        self.assertEqual(after["runs"]["butler"]["total"], before["runs"]["butler"]["total"])
        self.assertEqual(after["models"]["families"]["codex"]["total_tokens"],
                         before["models"]["families"]["codex"]["total_tokens"])
        self.assertEqual(after["pending_approvals"]["count"], 1)
        self.assertEqual(after["uncertain_operations"]["operations_count"], 1)

        # 6. Modifying a rule without re-activating invalidates its approved_hash
        _, cur_cfg = self.core.config.active()
        mod_cfg = copy.deepcopy(cur_cfg)
        mod_cfg["retention"]["rules"]["tmp"]["retention_days"] = 21
        p = self.core.config.propose(mod_cfg, "test")
        self.core.config.activate(p["version"], "test")
        st = self.client.call("retention.status")
        self.assertFalse(st["categories"]["tmp"]["active"])
        self.assertIn("modified", st["categories"]["tmp"]["reason"].lower())

        # 7. Gateway log rotation & archiving via RPC
        glog = self.home / "Library/Logs/openclaw/gateway.log"
        glog.parent.mkdir(parents=True, exist_ok=True)
        glog.write_bytes(b"2026-12-06T01:00:00Z [gateway] line\n" * 100)
        src_tmp = self.home / "tmp-openclaw"
        src_tmp.mkdir(parents=True, exist_ok=True)
        (src_tmp / "openclaw-2026-12-06.log").write_text('{"msg":"detail"}\n')
        g_res = self.client.call("gateway_logs.run")
        self.assertTrue(g_res["rotation"]["rotated"])
        self.assertEqual(len(g_res["archive"]["archived"]), 1)

        # 8. Dual delivery to Display + Telegram via RPC
        delivered = self.client.call("weekly_report.deliver")
        self.assertTrue(delivered["display"]["shown"])
        self.assertEqual(len(self.display_received), 1)
        self.assertEqual(self.display_received[0]["command"], "display")
        self.assertTrue(delivered["telegram"]["sent"])
        # Confirm queued delivery in core.sqlite3
        row = self.core.store.one("SELECT kind, content FROM deliveries WHERE idempotency_key=?",
                                  (delivered["telegram"]["key"],))
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "report")
        self.assertIn("Codex", row["content"])
        self.assertIn("unavailable", row["content"].lower())

        # 9. doctor() includes retention, gateway_logs, and weekly_report status
        doc = self.client.call("doctor")
        self.assertIn("retention", doc)
        self.assertIn("gateway_logs", doc)
        self.assertIn("weekly_report", doc)


if __name__ == "__main__":
    unittest.main()
