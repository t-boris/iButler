"""BUG-037: zero-token deterministic lessons maintenance in System 3 and assertion-guarded
retirement of the three no-op / token-burning OpenClaw cron jobs.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from butler_core.system3 import BOOTSTRAP_INTERVAL, DECAY_INTERVAL, System3
from support import CoreCase, base_config

ZONE = ZoneInfo("America/Chicago")

PATCH_FILE = Path(__file__).resolve().parents[1] / "workspace/patches/retire_noop_crons.py"
_spec = importlib.util.spec_from_file_location("retire_noop_crons", PATCH_FILE)
retire = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(retire)

FAKE_LESSON_CLI = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
(here / "calls.jsonl").open("a").write(json.dumps({"cli": "butler-lesson", "args": args}) + "\n")
if (here / "fail_decay").exists() and args and args[0] == "decay":
    sys.stderr.write("simulated decay failure\n")
    sys.exit(2)
if args and args[0] == "decay":
    print("decayed 1 lessons")
    sys.exit(0)
sys.exit(0)
'''

FAKE_BOOTSTRAP_CLI = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
(here / "calls.jsonl").open("a").write(json.dumps({"cli": "butler-bootstrap", "args": args}) + "\n")
if (here / "fail_bootstrap").exists():
    sys.stderr.write("simulated bootstrap failure\n")
    sys.exit(1)
state = here / "state"
state.mkdir(parents=True, exist_ok=True)
out = state / "CURRENT-CONTEXT.md"
out.write_text("# Refreshed\n")
print(str(out))
sys.exit(0)
'''


def at(hour, minute=0, day=7):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=ZONE).timestamp()


def system3_config(**system3_overrides):
    config = base_config()
    config["scenarios"]["system3"] = {"enabled": True}
    config["system3"] = {"questions_per_week": 2, "analysis_interval": 21600, **system3_overrides}
    return config


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class System3MaintenanceTest(CoreCase):
    def setUp(self):
        super().setUp()
        self.clock.now = at(12)
        self.activate(system3_config())
        self.ws = self.tmp / "ws"
        self.lesson_cli = _write_exec(self.ws / "bin/butler-lesson", FAKE_LESSON_CLI)
        self.bootstrap_cli = _write_exec(self.ws / "bin/butler-bootstrap", FAKE_BOOTSTRAP_CLI)
        self.model_calls = []

        def model(prompt):
            self.model_calls.append(prompt)
            return {"cause": "other", "confidence": 0.5, "lesson": "test"}

        self.s3 = System3(
            self.core,
            model=model,
            workspace=self.ws,
            lesson_cli=self.lesson_cli,
            bootstrap_cli=self.bootstrap_cli,
            clock=self.clock,
        )
        self.core.lessons = self.s3

    def calls(self):
        path = self.ws / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def diagnostic_kinds(self):
        return [r["kind"] for r in self.core.store.query("SELECT kind FROM diagnostics ORDER BY id")]

    def alarm_keys(self):
        return [a["key"] for a in self.core.diagnostics.alarms()]

    def test_daily_bootstrap_and_weekly_decay_run_deterministically_without_double_bootstrap(self):
        first_now = self.clock.now
        result = self.s3.maybe_run()
        self.assertEqual(self.model_calls, [])  # zero LLM tokens spent on maintenance
        self.assertEqual(result["decay"], {"ran": True, "days": 30, "refreshed": True})
        self.assertNotIn("bootstrap", result)   # decay already refreshed context in this tick
        self.assertEqual(
            self.calls(),
            [
                {"cli": "butler-lesson", "args": ["decay", "--days", "30"]},
                {"cli": "butler-bootstrap", "args": []},
            ],
        )
        self.assertTrue((self.ws / "state/CURRENT-CONTEXT.md").is_file())
        self.assertEqual(self.core.store.meta("system3_decay_at"), str(first_now))
        self.assertEqual(self.core.store.meta("system3_bootstrap_at"), str(first_now))
        self.assertIn("system3.lessons_decayed", self.diagnostic_kinds())
        self.assertIn("system3.context_refreshed", self.diagnostic_kinds())
        self.assertNotIn("system3:maintenance", self.alarm_keys())

        snap = self.s3.snapshot()
        self.assertEqual(snap["last_bootstrap"], str(first_now))
        self.assertEqual(snap["last_decay"], str(first_now))

        # 10 minutes later: neither maintenance job runs again.
        self.clock.advance(600)
        second = self.s3.maybe_run()
        self.assertNotIn("decay", second)
        self.assertNotIn("bootstrap", second)
        self.assertEqual(len(self.calls()), 2)

        # After 24h: daily bootstrap runs alone; weekly decay waits for 7 days.
        self.clock.advance(BOOTSTRAP_INTERVAL - 600)
        day2_now = self.clock.now
        day2 = self.s3.maybe_run()
        self.assertNotIn("decay", day2)
        self.assertEqual(day2["bootstrap"], {"ran": True})
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual(self.calls()[-1], {"cli": "butler-bootstrap", "args": []})
        self.assertEqual(self.core.store.meta("system3_bootstrap_at"), str(day2_now))
        self.assertEqual(self.core.store.meta("system3_decay_at"), str(first_now))

        # After 6 more days (7 days total since initial decay): decay + single bootstrap run.
        self.clock.advance(DECAY_INTERVAL - BOOTSTRAP_INTERVAL)
        week2_now = self.clock.now
        week2 = self.s3.maybe_run()
        self.assertEqual(week2["decay"], {"ran": True, "days": 30, "refreshed": True})
        self.assertNotIn("bootstrap", week2)
        self.assertEqual(
            self.calls()[3:],
            [
                {"cli": "butler-lesson", "args": ["decay", "--days", "30"]},
                {"cli": "butler-bootstrap", "args": []},
            ],
        )
        self.assertEqual(self.core.store.meta("system3_decay_at"), str(week2_now))
        self.assertEqual(self.core.store.meta("system3_bootstrap_at"), str(week2_now))

    def test_respects_enabled_switch_and_custom_intervals_and_decay_days(self):
        disabled = system3_config()
        disabled["scenarios"]["system3"] = {"enabled": False}
        self.activate(disabled)
        self.assertIsNone(self.s3.maybe_run())
        self.assertEqual(self.calls(), [])

        self.activate(system3_config(bootstrap_interval=3600, decay_interval=7200, decay_days=14))
        first = self.s3.maybe_run()
        self.assertEqual(first["decay"], {"ran": True, "days": 14, "refreshed": True})
        self.assertEqual(self.calls()[0]["args"], ["decay", "--days", "14"])

        # 1h later: bootstrap runs; decay waits until 2h.
        self.clock.advance(3600)
        mid = self.s3.maybe_run()
        self.assertEqual(mid["bootstrap"], {"ran": True})
        self.assertNotIn("decay", mid)

        # Another 1h later (2h total): decay runs with --days 14 + single bootstrap.
        self.clock.advance(3600)
        second = self.s3.maybe_run()
        self.assertEqual(second["decay"], {"ran": True, "days": 14, "refreshed": True})
        self.assertNotIn("bootstrap", second)

    def test_bootstrap_failure_raises_alarm_retries_and_clears_on_recovery(self):
        self.core.store.set_meta("system3_decay_at", self.clock.now)
        (self.ws / "fail_bootstrap").write_text("1")

        failed = self.s3.maybe_run()
        self.assertFalse(failed["bootstrap"]["ran"])
        self.assertIn("simulated bootstrap failure", failed["bootstrap"]["error"])
        self.assertIn("system3:maintenance", self.alarm_keys())
        self.assertIsNone(self.core.store.meta("system3_bootstrap_at"))

        # Next tick retries because timestamp did not advance.
        self.clock.advance(600)
        (self.ws / "fail_bootstrap").unlink()
        recovered = self.s3.maybe_run()
        self.assertEqual(recovered["bootstrap"], {"ran": True})
        self.assertNotIn("system3:maintenance", self.alarm_keys())
        self.assertEqual(self.core.store.meta("system3_bootstrap_at"), str(self.clock.now))

    def test_decay_failure_keeps_alarm_raised_even_if_bootstrap_succeeds_same_tick(self):
        (self.ws / "fail_decay").write_text("1")

        result = self.s3.maybe_run()
        self.assertFalse(result["decay"]["ran"])
        self.assertIn("simulated decay failure", result["decay"]["error"])
        self.assertEqual(result["bootstrap"], {"ran": True})
        self.assertIsNone(self.core.store.meta("system3_decay_at"))
        self.assertEqual(self.core.store.meta("system3_bootstrap_at"), str(self.clock.now))
        self.assertIn("system3:maintenance", self.alarm_keys())

        # Next tick retries decay and clears the alarm once decay succeeds.
        self.clock.advance(600)
        (self.ws / "fail_decay").unlink()
        recovered = self.s3.maybe_run()
        self.assertEqual(recovered["decay"], {"ran": True, "days": 30, "refreshed": True})
        self.assertNotIn("system3:maintenance", self.alarm_keys())
        self.assertEqual(self.core.store.meta("system3_decay_at"), str(self.clock.now))

    def test_decay_success_with_bootstrap_failure_avoids_double_decay_and_double_bootstrap(self):
        (self.ws / "fail_bootstrap").write_text("1")

        tick1 = self.s3.maybe_run()
        self.assertTrue(tick1["decay"]["ran"])
        self.assertFalse(tick1["decay"]["refreshed"])
        self.assertIn("simulated bootstrap failure", tick1["decay"]["refresh_error"])
        self.assertNotIn("bootstrap", tick1)  # do not retry bootstrap twice in the same tick
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.core.store.meta("system3_decay_at"), str(self.clock.now))
        self.assertIsNone(self.core.store.meta("system3_bootstrap_at"))
        self.assertIn("system3:maintenance", self.alarm_keys())

        # Next tick retries ONLY bootstrap (decay already ran and must not double-decay priorities).
        self.clock.advance(600)
        (self.ws / "fail_bootstrap").unlink()
        tick2 = self.s3.maybe_run()
        self.assertNotIn("decay", tick2)
        self.assertEqual(tick2["bootstrap"], {"ran": True})
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual(self.calls()[-1], {"cli": "butler-bootstrap", "args": []})
        self.assertNotIn("system3:maintenance", self.alarm_keys())
        self.assertEqual(self.core.store.meta("system3_bootstrap_at"), str(self.clock.now))

    def test_missing_clis_skip_gracefully_without_alarm_or_meta_change(self):
        empty_ws = self.tmp / "empty-ws"
        empty_ws.mkdir()
        s3 = System3(self.core, model=lambda p: {"cause": "other", "confidence": 0.5, "lesson": ""},
                     workspace=empty_ws, clock=self.clock)

        self.assertEqual(s3.refresh_context(), {"ran": False, "reason": "cli_missing"})
        self.assertEqual(s3.decay_lessons(), {"ran": False, "reason": "cli_missing"})
        result = s3.maybe_run()
        self.assertNotIn("decay", result)
        self.assertNotIn("bootstrap", result)
        self.assertEqual(self.alarm_keys(), [])
        self.assertIsNone(self.core.store.meta("system3_bootstrap_at"))
        self.assertIsNone(self.core.store.meta("system3_decay_at"))
        self.assertEqual(
            set(s3.snapshot()),
            {"enabled", "lessons", "unanalysed", "last_analysis", "last_check"},
        )

    def test_timeout_and_oserror_raise_maintenance_alarm(self):
        with patch("butler_core.system3.subprocess.run", side_effect=subprocess.TimeoutExpired(["butler-bootstrap"], 60)):
            res = self.s3.refresh_context()
        self.assertFalse(res["ran"])
        self.assertIn("TimeoutExpired", res["error"])
        self.assertIn("system3:maintenance", self.alarm_keys())

        self.core.diagnostics.clear_alarm("system3:maintenance")
        with patch("butler_core.system3.subprocess.run", side_effect=PermissionError("not executable")):
            res = self.s3.decay_lessons()
        self.assertFalse(res["ran"])
        self.assertIn("PermissionError", res["error"])
        self.assertIn("system3:maintenance", self.alarm_keys())

    def test_default_cli_paths_stay_inside_workspace(self):
        s3 = System3(self.core, workspace=self.ws, clock=self.clock)
        self.assertEqual(s3.bootstrap_cli, self.ws / "bin/butler-bootstrap")
        self.assertEqual(s3.lesson_cli, self.ws / "bin/butler-lesson")


def _synthetic_jobs(workspace_prefix="/tmp/fake-home/.openclaw/workspace-butler"):
    return {
        "version": 1,
        "jobs": [
            {
                "id": "keep-news-morning",
                "agentId": "butler",
                "name": "news-digest-morning",
                "enabled": True,
                "payload": {"kind": "agentTurn", "message": "Run news digest worker"},
                "delivery": {"mode": "announce", "channel": "telegram"},
            },
            {
                "id": retire.DREAMING_ID,
                "name": retire.DREAMING_NAME,
                "description": "[managed-by=memory-core.short-term-promotion]",
                "enabled": True,
                "payload": {"kind": "agentTurn", "message": retire.DREAMING_MESSAGE, "lightContext": True},
                "delivery": {"mode": "none"},
            },
            {
                "id": retire.DAILY_ID,
                "agentId": "butler",
                "name": retire.DAILY_NAME,
                "enabled": True,
                "payload": {
                    "kind": "agentTurn",
                    "message": (
                        "Daily lessons context refresh.\n\n"
                        f"Run: `Bash: {workspace_prefix}/bin/butler-bootstrap` "
                        "(rebuild state/CURRENT-CONTEXT.md so the next session sees the current top lessons)\n\n"
                        "Silent job. End your reply with exactly `NO_REPLY` and nothing else."
                    ),
                },
                "delivery": {"mode": "none"},
            },
            {
                "id": "keep-daily-analysis",
                "agentId": "butler",
                "name": "daily-analysis-morning",
                "enabled": True,
                "payload": {"kind": "agentTurn", "message": "Morning brief"},
                "delivery": {"mode": "announce", "channel": "last"},
            },
            {
                "id": retire.WEEKLY_ID,
                "agentId": "butler",
                "name": retire.WEEKLY_NAME,
                "enabled": True,
                "payload": {
                    "kind": "agentTurn",
                    "message": (
                        "Weekly maintenance: lessons decay.\n\n"
                        "Run these two commands:\n"
                        f"1. `Bash: {workspace_prefix}/bin/butler-lesson decay --days 30`\n"
                        "   (priority-1 for lessons not used in 30 days; floor at 0)\n"
                        f"2. `Bash: {workspace_prefix}/bin/butler-bootstrap`\n"
                        "   (rebuild state/CURRENT-CONTEXT.md so the next session sees the current top lessons)\n\n"
                        "Silent job. End your reply with exactly `NO_REPLY` and nothing else."
                    ),
                },
                "delivery": {"mode": "none", "channel": "last"},
            },
        ],
    }


def _synthetic_openclaw_config(*, memory_core_enabled=False):
    return {
        "plugins": {
            "entries": {
                "memory-core": {"enabled": memory_core_enabled},
                "butler-core-bridge": {"enabled": True},
            }
        }
    }


class RetireNoopCronsTest(unittest.TestCase):
    def _write_fixture(self, folder: Path, jobs=None, config=None):
        jobs_path = folder / "jobs.json"
        config_path = folder / "openclaw.json"
        jobs_path.write_text(json.dumps(_synthetic_jobs() if jobs is None else jobs, indent=2), encoding="utf-8")
        config_path.write_text(
            json.dumps(_synthetic_openclaw_config() if config is None else config, indent=2),
            encoding="utf-8",
        )
        return jobs_path, config_path

    def _removing_runner(self, jobs_path: Path, calls: list):
        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            self.assertEqual(cmd[1:3], ["cron", "rm"])
            target_id = cmd[3]
            data = json.loads(jobs_path.read_text(encoding="utf-8"))
            data["jobs"] = [j for j in data["jobs"] if j.get("id") != target_id]
            jobs_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=f"removed {target_id}\n", stderr="")

        return fake_runner

    def test_read_only_check_detects_all_three_jobs_and_leaves_files_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            jobs_path, config_path = self._write_fixture(folder)
            before = jobs_path.read_bytes()

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path)])

            self.assertEqual(code, 1)
            output = buf.getvalue()
            for job_id in (retire.DREAMING_ID, retire.DAILY_ID, retire.WEEKLY_ID):
                self.assertIn(f"openclaw cron rm {job_id}", output)
            self.assertEqual(jobs_path.read_bytes(), before)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["jobs.json", "openclaw.json"])

    def test_refuses_when_memory_core_is_enabled_or_missing(self):
        for label, cfg in (
            ("memory-core enabled", _synthetic_openclaw_config(memory_core_enabled=True)),
            ("memory-core entry missing", {"plugins": {"entries": {}}}),
            ("plugins missing", {}),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                jobs_path, config_path = self._write_fixture(folder, config=cfg)
                before = jobs_path.read_bytes()
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path), "--apply"])
                self.assertEqual(code, 2)
                self.assertIn("memory-core", err.getvalue())
                self.assertEqual(jobs_path.read_bytes(), before)
                self.assertEqual(sorted(p.name for p in folder.iterdir()), ["jobs.json", "openclaw.json"])

    def test_refuses_customized_prompts_delivery_or_agent(self):
        def mutate(job_id, fn):
            doc = _synthetic_jobs()
            for job in doc["jobs"]:
                if job["id"] == job_id:
                    fn(job)
            return doc

        cases = {
            "dreaming prompt customized": mutate(retire.DREAMING_ID, lambda j: j["payload"].update(message="custom dream")),
            "daily prompt extra step": mutate(
                retire.DAILY_ID,
                lambda j: j["payload"].update(message=j["payload"]["message"] + "\nAlso send Telegram digest."),
            ),
            "daily prompt missing NO_REPLY": mutate(
                retire.DAILY_ID,
                lambda j: j["payload"].update(message=j["payload"]["message"].replace("NO_REPLY", "DONE")),
            ),
            "daily delivery announced": mutate(retire.DAILY_ID, lambda j: j["delivery"].update(mode="announce")),
            "weekly decay days changed": mutate(
                retire.WEEKLY_ID,
                lambda j: j["payload"].update(message=j["payload"]["message"].replace("--days 30", "--days 7")),
            ),
            "weekly extra command": mutate(
                retire.WEEKLY_ID,
                lambda j: j["payload"].update(message=j["payload"]["message"] + "\n3. `Bash: echo extra`"),
            ),
            "weekly wrong agent": mutate(retire.WEEKLY_ID, lambda j: j.update(agentId="tetyana-dyck")),
        }

        for label, doc in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                jobs_path, config_path = self._write_fixture(folder, jobs=doc)
                before = jobs_path.read_bytes()
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path), "--apply"])
                self.assertEqual(code, 2, f"{label}: stderr={err.getvalue()}")
                self.assertEqual(jobs_path.read_bytes(), before)
                self.assertEqual(sorted(p.name for p in folder.iterdir()), ["jobs.json", "openclaw.json"])

    def test_refuses_missing_or_invalid_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            jobs_path, config_path = self._write_fixture(folder)

            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    retire.main(["--jobs", str(folder / "missing.json"), "--openclaw-config", str(config_path)]),
                    2,
                )
                self.assertEqual(
                    retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(folder / "missing.json")]),
                    2,
                )

            jobs_path.write_text("{broken json", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path)]),
                    2,
                )

            jobs_path.write_text(json.dumps({"jobs": "not-a-list"}), encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path)]),
                    2,
                )

    def test_apply_backs_up_calls_openclaw_cron_rm_preserves_other_jobs_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            jobs_path, config_path = self._write_fixture(folder)
            original = jobs_path.read_bytes()
            calls: list = []
            today = dt.date(2026, 12, 7)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = retire.main(
                    [
                        "--jobs", str(jobs_path),
                        "--openclaw-config", str(config_path),
                        "--openclaw-bin", "/fake/bin/openclaw",
                        "--apply",
                    ],
                    runner=self._removing_runner(jobs_path, calls),
                    today=today,
                )

            self.assertEqual(code, 0, out.getvalue())
            self.assertEqual(
                calls,
                [
                    ["/fake/bin/openclaw", "cron", "rm", retire.DREAMING_ID],
                    ["/fake/bin/openclaw", "cron", "rm", retire.DAILY_ID],
                    ["/fake/bin/openclaw", "cron", "rm", retire.WEEKLY_ID],
                ],
            )
            backup = folder / "jobs.json.bak-bug037-2026-12-07"
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_bytes(), original)

            remaining_jobs = json.loads(jobs_path.read_text(encoding="utf-8"))["jobs"]
            self.assertEqual([j["id"] for j in remaining_jobs], ["keep-news-morning", "keep-daily-analysis"])

            # Idempotent: read-only check and --apply both return 0 with no further CLI calls.
            calls.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path)]), 0)
                self.assertEqual(
                    retire.main(
                        ["--jobs", str(jobs_path), "--openclaw-config", str(config_path), "--apply"],
                        runner=self._removing_runner(jobs_path, calls),
                        today=today,
                    ),
                    0,
                )
            self.assertEqual(calls, [])

            # Never overwrite an existing same-day backup even if the jobs reappear.
            jobs_path.write_bytes(original)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code_again = retire.main(
                    ["--jobs", str(jobs_path), "--openclaw-config", str(config_path), "--apply"],
                    runner=self._removing_runner(jobs_path, calls),
                    today=today,
                )
            self.assertEqual(code_again, 2)
            self.assertIn("refusing to overwrite a backup", err.getvalue())
            self.assertEqual(calls, [])

    def test_apply_fails_loudly_on_cli_error_or_unremoved_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            jobs_path, config_path = self._write_fixture(folder)

            def failing_runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gateway unreachable")

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = retire.main(
                    ["--jobs", str(jobs_path), "--openclaw-config", str(config_path), "--apply"],
                    runner=failing_runner,
                    today=dt.date(2026, 12, 7),
                )
            self.assertEqual(code, 2)
            self.assertIn("gateway unreachable", err.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            jobs_path, config_path = self._write_fixture(folder)

            def noop_runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = retire.main(
                    ["--jobs", str(jobs_path), "--openclaw-config", str(config_path), "--apply"],
                    runner=noop_runner,
                    today=dt.date(2026, 12, 7),
                )
            self.assertEqual(code, 2)
            self.assertIn("still active", err.getvalue())

    def test_disabled_target_jobs_count_as_already_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            doc = _synthetic_jobs()
            for job in doc["jobs"]:
                if job["id"] in (retire.DREAMING_ID, retire.DAILY_ID, retire.WEEKLY_ID):
                    job["enabled"] = False
            jobs_path, config_path = self._write_fixture(folder, jobs=doc)

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path)]), 0)
                self.assertEqual(
                    retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path), "--apply"]),
                    0,
                )
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["jobs.json", "openclaw.json"])

    def test_realistic_cron_registry_matches_expected_safety_assertions_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            realistic = _synthetic_jobs()
            realistic["jobs"].append({
                "id": "keep-bamberg-morning",
                "agentId": "bamberg-news",
                "name": "bamberg-news-morning",
                "enabled": True,
                "schedule": {"kind": "cron", "expr": "0 8 * * *", "tz": "America/Chicago"},
                "payload": {"kind": "agentTurn", "message": "Produce Bamberg morning brief"},
                "delivery": {"mode": "announce", "channel": "telegram"},
            })
            jobs_path, config_path = self._write_fixture(folder, jobs=realistic)
            before_jobs = jobs_path.read_bytes()
            before_cfg = config_path.read_bytes()

            plan = retire.inspect_jobs(jobs_path, config_path)
            self.assertEqual([item["id"] for item in plan], [retire.DREAMING_ID, retire.DAILY_ID, retire.WEEKLY_ID])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path)])
            self.assertEqual(code, 1)
            self.assertEqual(jobs_path.read_bytes(), before_jobs)
            self.assertEqual(config_path.read_bytes(), before_cfg)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["jobs.json", "openclaw.json"])

            # Once retired, a registry with only non-target jobs reports 0 and stays untouched byte-for-byte.
            cleaned = {
                "version": 1,
                "jobs": [j for j in realistic["jobs"] if j["id"] not in (retire.DREAMING_ID, retire.DAILY_ID, retire.WEEKLY_ID)],
            }
            jobs_path.write_text(json.dumps(cleaned, indent=2), encoding="utf-8")
            before_clean = jobs_path.read_bytes()
            self.assertEqual(retire.inspect_jobs(jobs_path, config_path), [])
            with contextlib.redirect_stdout(io.StringIO()):
                code_clean = retire.main(["--jobs", str(jobs_path), "--openclaw-config", str(config_path)])
            self.assertEqual(code_clean, 0)
            self.assertEqual(jobs_path.read_bytes(), before_clean)
            self.assertEqual(config_path.read_bytes(), before_cfg)


if __name__ == "__main__":
    unittest.main()
