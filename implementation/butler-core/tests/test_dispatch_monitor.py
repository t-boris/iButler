"""BUG-018: a worker that finished but never exits is not a timeout.

Eight of eighteen video dispatches since 2026-11-02 were recorded as failed ("worker exited -1") although the Claude CLI had
written a successful final result minutes after the start; the CLI then kept running (a background task of its own) until the
monitor's one-hour timeout killed it. The monitor now ends a worker that wrote its final ``result`` and stayed silent, and takes
the outcome from that result. Runs the repository copy of the dispatcher (news-video/live-patches/lib/dispatch.py).

BUG-041: 67 dispatches since 2026-11-10 ended ``done`` with a ``PermissionError ... Operation not permitted`` in the worker's
stderr and nobody could tell what had been refused. The worker's own status and exit code stay as it reported them (a denial
can be a probe the worker recovered from), but the monitor now records the denial evidence and puts it in the owner's status
line and in the butler's wake, which is told to verify the effect before reporting success.
"""
import json
import os
import shutil
import subprocess
import time
import unittest
from pathlib import Path

from butler_core.adapters import butler as workspace_adapters
from test_dispatch import INSTALLED, PYTHON, fake_workspace, substitute
from test_runtime import short_dir

REPOSITORY_COPY = Path(__file__).resolve().parents[2] / "news-video/live-patches/lib/dispatch.py"
RESULT = '{"type":"result","subtype":"%s","is_error":%s,"total_cost_usd":%s,"usage":{"input_tokens":10,"output_tokens":5}}'


@unittest.skipUnless(REPOSITORY_COPY.is_file() and PYTHON.exists() and (INSTALLED / "lib/cost.py").is_file(),
                     "Butler workspace not installed")
class MonitorHarness(unittest.TestCase):
    """A fake workspace running the repository copy of the dispatcher, with a recording notifier and gateway CLI."""

    def setUp(self):
        self.root = short_dir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        # The dispatcher writes wake failures to ~/.openclaw/wrappers/locks/notify-failures.log: never the owner's.
        # Provide a synthetic runtime.json inside the private HOME so wake tests exercise shared config (BUG-043).
        self.private_home = short_dir()
        self.addCleanup(shutil.rmtree, self.private_home, ignore_errors=True)
        runtime_dir = self.private_home / ".local/share/butler-core"
        runtime_dir.mkdir(parents=True)
        (runtime_dir / "runtime.json").write_text(json.dumps({"schema": 1, "owner_telegram_id": "900001"}))
        self.ws = fake_workspace(self.root, dispatcher=REPOSITORY_COPY)
        source = (self.ws / "lib/dispatch.py").read_text()
        # Seconds instead of minutes, so the tests wait for the real mechanism and not for a clock.
        source = substitute(source, "RESULT_IDLE_GRACE = 300", "RESULT_IDLE_GRACE = 2")
        source = substitute(source, "MONITOR_POLL = 5", "MONITOR_POLL = 0.2")
        source = substitute(source, "TERMINATE_GRACE = 15", "TERMINATE_GRACE = 1.5")
        # Record what the owner and the butler would be told (the fake workspace's notifier and gateway CLI do nothing).
        (self.ws / "bin").mkdir(exist_ok=True)
        notify = self.ws / "bin/butler-notify"
        notify.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> '{self.ws}/notes.log'\n")
        notify.chmod(0o755)
        agent = self.ws / "fake-openclaw"
        agent.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{self.ws}/wakes.log'\n"
                         f"exit \"$(cat '{self.ws}/wake-exit' 2>/dev/null || echo 0)\"\n")
        agent.chmod(0o755)
        source = substitute(source, 'OPENCLAW_BIN = "/usr/bin/true"', f'OPENCLAW_BIN = "{self.ws}/fake-openclaw"')
        (self.ws / "lib/dispatch.py").write_text(source)

    def notes(self):
        path = self.ws / "notes.log"
        return path.read_text() if path.exists() else ""

    def wakes(self):
        path = self.ws / "wakes.log"
        return path.read_text() if path.exists() else ""

    def backend(self, script):
        path = self.ws / "fake-backend"
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)

    def run_monitor(self, timeout=60, ident="20261110-050018-abc123"):
        directory = self.ws / "state/dispatches" / ident
        directory.mkdir(parents=True)
        (directory / "output.log").touch()
        (directory / "stderr.log").touch()
        (directory / "meta.json").write_text(json.dumps({
            "dispatch_id": ident, "task_kind": "review", "backend": "claude", "model": "sonnet",
            "project_path": str(self.ws / "projects/demo"), "prompt": "check", "timeout": timeout, "chain_depth": 1,
            "started_at": "2026-11-10T05:00:18", "started_at_ts": int(time.time()), "status": "running",
            "monitor_pid": None}))
        started = time.monotonic()
        subprocess.run([str(PYTHON), "-m", "lib.dispatch", "_monitor", ident], cwd=self.ws, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(self.ws), "HOME": str(self.private_home)}, capture_output=True)
        took = time.monotonic() - started
        result = json.loads((directory / "result.json").read_text())
        meta = json.loads((directory / "meta.json").read_text())
        return result, meta, (directory / "stderr.log").read_text(), (directory / "output.log").read_text(), took


@unittest.skipUnless(REPOSITORY_COPY.is_file() and PYTHON.exists() and (INSTALLED / "lib/cost.py").is_file(),
                     "Butler workspace not installed")
class MonitorTest(MonitorHarness):
    def test_a_worker_that_hangs_after_its_final_result_is_ended_and_counted_as_finished(self):
        self.backend(f"echo '{RESULT % ('success', 'false', '4.0')}'\nexec sleep 600\n")
        result, meta, stderr, _, took = self.run_monitor()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(meta["status"], "done")
        self.assertLess(took, 30)                                       # not the 60 s timeout, let alone an hour
        self.assertIn("final result", stderr)
        self.assertNotIn("timeout", stderr)

    def test_the_cost_is_the_one_the_worker_reported(self):
        self.backend(f"echo '{RESULT % ('success', 'false', '4.0')}'\nexec sleep 600\n")
        result, *_ = self.run_monitor()
        self.assertEqual(result["estimated_cost_usd"], 4.0)             # the price table knows no Sonnet 5: it said 0.0
        self.assertEqual(result["input_tokens"], 10)

    def test_a_failed_final_result_that_hangs_is_a_failure(self):
        self.backend(f"echo '{RESULT % ('error_during_execution', 'true', '0.5')}'\nexec sleep 600\n")
        result, meta, stderr, *_ = self.run_monitor()
        self.assertEqual((result["exit_code"], meta["status"]), (1, "failed"))
        self.assertIn("final result", stderr)

    def test_a_worker_that_ignores_the_polite_stop_is_killed(self):
        self.backend(f"trap '' TERM\necho '{RESULT % ('success', 'false', '1.0')}'\nwhile true; do sleep 1; done\n")
        result, _, _, _, took = self.run_monitor()
        self.assertEqual(result["exit_code"], 0)
        self.assertLess(took, 30)

    def test_more_output_after_a_result_means_the_worker_is_still_working(self):
        # A new turn can follow a result (a background task finished). Silence is what ends a worker, not the result itself.
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\nsleep 1\necho '{{\"type\":\"assistant\"}}'\nsleep 1\n"
                     f"echo '{RESULT % ('success', 'false', '2.0')}'\nexit 0\n")
        result, meta, stderr, output, _ = self.run_monitor()
        self.assertEqual((result["exit_code"], meta["status"]), (0, "done"))
        self.assertNotIn("final result", stderr)                        # it exited by itself
        self.assertEqual(output.count('"type":"result"'), 2)
        self.assertEqual(result["estimated_cost_usd"], 2.0)             # the last result counts

    def test_a_real_timeout_is_still_a_timeout(self):
        self.backend("echo '{\"type\":\"assistant\"}'\nexec sleep 600\n")
        result, meta, stderr, _, took = self.run_monitor(timeout=3)
        self.assertEqual((result["exit_code"], meta["status"]), (-1, "failed"))
        self.assertIn("timeout after 3s", stderr)
        self.assertLess(took, 30)

    def test_a_worker_that_exits_by_itself_keeps_its_own_exit_code(self):
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\nexit 3\n")
        result, meta, stderr, *_ = self.run_monitor()
        self.assertEqual((result["exit_code"], meta["status"]), (3, "failed"))
        self.assertNotIn("final result", stderr)


@unittest.skipUnless(REPOSITORY_COPY.is_file() and PYTHON.exists() and (INSTALLED / "lib/cost.py").is_file(),
                     "Butler workspace not installed")
class StatusNoiseTest(MonitorHarness):
    """BUG-038: one status message per dispatch (3,113 in 27 days, about 7 for each of 426 dispatches).

    The monitor owns the routine status and sends exactly one line when the run ends; the worker is no longer asked to
    send start, milestone and end lines of its own. A failure is one line that says so.
    """

    def notes_list(self):
        return [line for line in self.notes().splitlines() if line.strip()]

    def test_a_successful_run_sends_exactly_one_status_line_and_it_is_the_end(self):
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\n")
        self.run_monitor()
        (line,) = self.notes_list()
        self.assertTrue(line.startswith("✅ review"), line)
        self.assertNotIn("▶", self.notes())

    def test_a_failed_run_is_one_line_that_says_failed_with_the_exit_code(self):
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\nexit 3\n")
        self.run_monitor()
        (line,) = self.notes_list()
        self.assertTrue(line.startswith("❌ review"), line)
        self.assertIn("FAILED", line)
        self.assertIn("exit 3", line)

    def test_a_timeout_is_one_line_not_two(self):
        self.backend("echo '{\"type\":\"assistant\"}'\nexec sleep 600\n")
        self.run_monitor(timeout=3)
        (line,) = self.notes_list()
        self.assertIn("FAILED", line)
        self.assertIn("timeout after 3s", line)

    def test_a_setup_failure_is_one_line(self):
        (self.ws / "fake-backend").unlink()
        self.run_monitor()
        (line,) = self.notes_list()
        self.assertTrue(line.startswith("❌ review"), line)
        self.assertIn("setup failed", line)

    def test_the_worker_is_no_longer_asked_for_start_milestone_and_end_messages(self):
        done = subprocess.run([str(PYTHON), "-c", "from lib import dispatch; print(dispatch.NOTIFY_PREAMBLE)"], cwd=self.ws,
                              capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(self.ws)})
        self.assertEqual(done.returncode, 0, done.stderr)
        preamble = done.stdout
        for old in ("AT START", "AT EACH MILESTONE", "AT END", "Required updates"):
            self.assertNotIn(old, preamble)
        self.assertIn("only when", preamble)                       # a decision of Boris's or a blocker is still reportable
        self.assertIn("butler-notify", preamble)


@unittest.skipUnless(REPOSITORY_COPY.is_file() and PYTHON.exists() and (INSTALLED / "lib/cost.py").is_file(),
                     "Butler workspace not installed")
class WakeReplayTest(MonitorHarness):
    """BUG-030: a dropped wake is retried once if it is under 24 hours old and was a definite failure; everything else is
    reported once. The append-only pending-wakes.jsonl is never rewritten, resolutions go to a file of their own."""

    NOW = None

    def setUp(self):
        super().setUp()
        self.state = self.ws / "state"
        self.state.mkdir(exist_ok=True)
        self.pending = self.state / "pending-wakes.jsonl"
        self.home = self.private_home

    def entry(self, ident, reason, age_hours=1.0, exit_code=0, with_dispatch=True):
        import datetime as dt
        at = (dt.datetime.now() - dt.timedelta(hours=age_hours)).isoformat(timespec="seconds")
        if with_dispatch:
            directory = self.state / "dispatches" / ident
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "meta.json").write_text(json.dumps({
                "dispatch_id": ident, "task_kind": "review", "backend": "claude", "model": "sonnet",
                "project_path": str(self.ws / "projects/demo"), "chain_depth": 1, "status": "done"}))
            (directory / "output.log").write_text("ok\n")
        line = json.dumps({"dispatch_id": ident, "task_kind": "review", "exit_code": exit_code, "reason": reason, "at": at})
        with self.pending.open("a") as f:
            f.write(line + "\n")

    def replay(self, *extra):
        done = subprocess.run([str(PYTHON), "-m", "lib.dispatch", "replay-wakes", "--json", *extra], cwd=self.ws,
                              capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PYTHONPATH": str(self.ws), "HOME": str(self.home)})
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def wake_count(self):
        return self.wakes().count("--session-key")

    def resolved(self):
        path = self.state / "pending-wakes-resolved.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_definite_failure_under_a_day_old_is_retried_once_and_only_once(self):
        self.entry("20261207-100000-aaaaaa", "wake exit 1", exit_code=0)
        summary = self.replay()
        self.assertEqual(summary["replayed"], 1)
        self.assertEqual(self.wake_count(), 1)
        self.assertIn("20261207-100000-aaaaaa", self.wakes())
        self.assertIn("replayed", self.wakes())                      # the butler is told this is a late delivery
        self.replay()
        self.assertEqual(self.wake_count(), 1)                       # a second run never sends it again
        self.assertEqual([r["outcome"] for r in self.resolved()], ["replayed"])

    def test_a_wake_skipped_because_another_was_in_flight_is_retried(self):
        self.entry("20261207-100001-aaaaab", "skipped: another wake in flight (butler busy)")
        self.assertEqual(self.replay()["replayed"], 1)

    def test_a_timeout_may_already_have_delivered_so_it_is_reported_not_replayed(self):
        self.entry("20261207-100002-aaaaac", "timeout (butler busy)")
        summary = self.replay()
        self.assertEqual((summary["replayed"], summary["reported"]["unknown"]), (0, 1))
        self.assertEqual(self.wake_count(), 0)
        self.assertEqual([r["outcome"] for r in self.resolved()], ["reported:unknown"])

    def test_an_entry_older_than_a_day_is_reported_not_replayed(self):
        self.entry("20261205-100003-aaaaad", "wake exit 1", age_hours=30)
        summary = self.replay()
        self.assertEqual((summary["replayed"], summary["reported"]["stale"]), (0, 1))
        self.assertEqual(self.wake_count(), 0)

    def test_a_retry_that_fails_again_is_reported_and_not_retried_a_second_time(self):
        self.entry("20261207-100004-aaaaae", "wake exit 1")
        (self.ws / "wake-exit").write_text("1")
        summary = self.replay()
        self.assertEqual((summary["replayed"], summary["reported"]["failed_again"]), (0, 1))
        (self.ws / "wake-exit").write_text("0")
        self.replay()
        self.assertEqual(self.wake_count(), 1)                       # only the one failed retry was ever sent

    def test_one_summary_message_is_sent_for_everything_that_was_not_replayed(self):
        self.entry("20261207-100005-aaaaaf", "timeout (butler busy)")
        self.entry("20261205-100006-aaaaa1", "wake exit 1", age_hours=30)
        self.entry("20261207-100007-aaaaa2", "wake exit 1")
        self.replay()
        (line,) = self.notes().strip().splitlines()
        self.assertIn("1 replayed", line)
        self.assertIn("1 older than 24 h", line)
        self.assertIn("1 delivery unknown", line)
        self.replay()
        self.assertEqual(len(self.notes().strip().splitlines()), 1)  # nothing new, nothing said

    def test_nothing_pending_says_nothing(self):
        self.assertEqual(self.replay()["replayed"], 0)
        self.assertEqual(self.notes(), "")

    def test_the_append_only_file_is_never_rewritten(self):
        self.entry("20261207-100008-aaaaa3", "wake exit 1")
        self.entry("20261205-100009-aaaaa4", "timeout (butler busy)", age_hours=48)
        before = self.pending.read_bytes()
        self.replay()
        self.assertEqual(self.pending.read_bytes(), before)

    def test_a_busy_gateway_leaves_the_entry_open_for_later(self):
        import fcntl
        self.entry("20261207-100010-aaaaa5", "wake exit 1")
        with open(self.state / "wake.lock", "w") as held:             # another wake is running
            fcntl.flock(held, fcntl.LOCK_EX)
            summary = self.replay()
        self.assertEqual((summary["replayed"], self.wake_count()), (0, 0))
        self.assertEqual(self.resolved(), [])                         # not consumed: the retry is still owed
        self.assertEqual(self.replay()["replayed"], 1)

    def test_two_replays_at_the_same_time_send_each_wake_once(self):
        import fcntl
        self.entry("20261207-100011-aaaaa6", "wake exit 1")
        with open(self.state / "wake-replay.lock", "w") as held:      # a replay is already running
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertTrue(self.replay()["busy"])
        self.assertEqual(self.wake_count(), 0)
        self.assertEqual(self.replay()["replayed"], 1)

    def test_a_missing_dispatch_record_and_a_broken_line_do_not_stop_the_rest(self):
        self.entry("20261207-100012-aaaaa7", "wake exit 1", with_dispatch=False)
        with self.pending.open("a") as f:
            f.write("{not json\n")
        self.entry("20261207-100013-aaaaa8", "wake exit 1")
        summary = self.replay()
        self.assertEqual((summary["replayed"], summary["reported"]["no_record"]), (1, 1))

    def test_at_most_three_wakes_are_replayed_per_run(self):
        for index in range(5):
            self.entry(f"20261207-10002{index}-bbbbb{index}", "wake exit 1")
        self.assertEqual(self.replay()["replayed"], 3)
        self.assertEqual(self.replay()["replayed"], 2)

    def test_a_successful_wake_at_the_end_of_a_dispatch_replays_the_earlier_ones(self):
        self.entry("20261207-100030-ccccc1", "wake exit 1")
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\n")
        self.run_monitor()
        self.assertEqual(self.wake_count(), 2)                        # this dispatch's wake, then the late one
        self.assertIn("20261207-100030-ccccc1", self.wakes())

    def test_a_failed_wake_at_the_end_of_a_dispatch_replays_nothing(self):
        self.entry("20261207-100031-ccccc2", "wake exit 1")
        (self.ws / "wake-exit").write_text("1")
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\n")
        self.run_monitor()
        self.assertEqual(self.wake_count(), 1)                        # the gateway is not answering: no point


@unittest.skipUnless(REPOSITORY_COPY.is_file() and PYTHON.exists() and (INSTALLED / "lib/cost.py").is_file(),
                     "Butler workspace not installed")
class WakeObservabilityTest(MonitorHarness):
    """BUG-043: a failure in the wake path is logged, never swallowed."""

    def setUp(self):
        super().setUp()
        self.state = self.ws / "state"
        self.state.mkdir(exist_ok=True)
        self.pending = self.state / "pending-wakes.jsonl"
        self.home = self.private_home

    def failure_log(self):
        path = self.home / ".openclaw/wrappers/locks/notify-failures.log"
        return path.read_text() if path.exists() else ""

    def run_with_home(self):
        directory = self.ws / "state/dispatches/20261207-110000-dddddd"
        directory.mkdir(parents=True)
        (directory / "output.log").touch()
        (directory / "stderr.log").touch()
        (directory / "meta.json").write_text(json.dumps({
            "dispatch_id": "20261207-110000-dddddd", "task_kind": "review", "backend": "claude", "model": "sonnet",
            "project_path": str(self.ws / "projects/demo"), "prompt": "check", "timeout": 60, "chain_depth": 1,
            "started_at": "2026-12-07T11:00:00", "started_at_ts": int(time.time()), "status": "running", "monitor_pid": None}))
        subprocess.run([str(PYTHON), "-m", "lib.dispatch", "_monitor", "20261207-110000-dddddd"], cwd=self.ws, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(self.ws), "HOME": str(self.home)}, capture_output=True)

    def test_a_wake_that_cannot_be_recorded_for_catch_up_is_logged(self):
        self.pending.mkdir()                                          # appending to a directory fails
        (self.ws / "wake-exit").write_text("1")
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\n")
        self.run_with_home()
        log = self.failure_log()
        self.assertIn("could not record the pending wake", log)
        self.assertIn("20261207-110000-dddddd", log)

    def test_a_notifier_that_cannot_run_is_logged(self):
        (self.ws / "bin/butler-notify").unlink()
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\n")
        self.run_with_home()
        self.assertIn("status notice not sent", self.failure_log())

    def test_missing_owner_id_logs_failure_and_skips_wake(self):
        (self.home / ".local/share/butler-core/runtime.json").unlink()
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\n")
        self.run_with_home()
        self.assertIn("owner Telegram id not configured", self.failure_log())
        self.assertEqual(self.wakes(), "")

    def test_schema_true_and_null_openclaw_json_fail_closed_without_crash(self):
        (self.home / ".local/share/butler-core/runtime.json").write_text(
            json.dumps({"schema": True, "owner_telegram_id": "900001", "node_bin": str(self.home / "dead/bin")})
        )
        oc = self.home / ".openclaw/openclaw.json"
        oc.parent.mkdir(parents=True, exist_ok=True)
        oc.write_text(json.dumps({"channels": None}))
        self.backend(f"echo '{RESULT % ('success', 'false', '1.0')}'\n")
        self.run_with_home()
        self.assertIn("owner Telegram id not configured", self.failure_log())
        self.assertEqual(self.wakes(), "")


HOME = str(Path.home())
VAULT_RULE = f"{HOME}/Documents/KnowledgeDB/Butler/Rules/L-2026-05-26-1.md"
VAULT_NOTE = f"{HOME}/Documents/KnowledgeDB/Research/note-1234567890.md"


def refused(path):
    return f"PermissionError: [Errno 1] Operation not permitted: '{path}'"


@unittest.skipUnless(REPOSITORY_COPY.is_file() and PYTHON.exists() and (INSTALLED / "lib/cost.py").is_file(),
                     "Butler workspace not installed")
class AccessDenialTest(MonitorHarness):
    """BUG-041: access denials are evidence on the run, in the owner's status line and in the butler's wake."""

    def succeed_after(self, *stderr_lines, code=0):
        echo = "".join(f"echo \"{line}\" >&2\n" for line in stderr_lines)
        self.backend(echo + f"echo '{RESULT % ('success', 'false', '1.0')}'\nexit {code}\n")

    def test_a_done_run_keeps_its_status_and_records_how_often_and_where_access_was_denied(self):
        self.succeed_after(refused(VAULT_RULE), refused(VAULT_RULE), refused(VAULT_NOTE))
        result, meta, *_ = self.run_monitor()
        self.assertEqual((result["exit_code"], meta["status"]), (0, "done"))          # the worker's own outcome stays
        self.assertEqual(result["denials"]["count"], 3)
        self.assertEqual(result["denials"]["paths"], ["~/Documents/KnowledgeDB/Butler/Rules/L-2026-05-26-1.md",
                                                      "~/Documents/KnowledgeDB/Research/note-####890.md"])
        self.assertEqual(meta["denials"], result["denials"])

    def test_only_masked_details_are_stored(self):
        self.succeed_after(refused(VAULT_RULE))
        result, meta, *_ = self.run_monitor()
        self.assertNotIn(HOME, json.dumps(result))
        self.assertNotIn(HOME, json.dumps(meta))

    def test_at_most_five_paths_are_kept_but_every_denial_is_counted(self):
        self.succeed_after(*[refused(f"{HOME}/Documents/KnowledgeDB/n{i}.md") for i in range(8)])
        result, *_ = self.run_monitor()
        self.assertEqual(result["denials"]["count"], 8)
        self.assertEqual(len(result["denials"]["paths"]), 5)

    def test_the_owner_status_line_says_so(self):
        self.succeed_after(refused(VAULT_RULE), refused(VAULT_NOTE))
        self.run_monitor()
        final = self.notes().strip().splitlines()[-1]
        self.assertIn("✅", final)
        self.assertIn("2 access denials", final)
        self.assertIn("~/Documents/KnowledgeDB/Butler/Rules/L-2026-05-26-1.md", final)
        self.assertNotIn(HOME, self.notes())

    def test_the_butler_is_told_to_verify_the_effect_before_reporting_success(self):
        self.succeed_after(refused(VAULT_RULE))
        self.run_monitor()
        wake = self.wakes()
        self.assertIn("denied 1 time", wake)
        self.assertIn("~/Documents/KnowledgeDB/Butler/Rules/L-2026-05-26-1.md", wake)
        self.assertIn("verify", wake)
        self.assertIn("before you report success", wake)
        self.assertNotIn(HOME, wake)

    def test_a_denial_the_worker_recovered_from_is_still_reported_not_hidden_and_not_turned_into_a_failure(self):
        # An optional probe (a chmod on a rule file) refused, the job then finished: indistinguishable from a lost write
        # by stderr alone, so the run stays done and the verification is handed to the butler.
        self.succeed_after(f"chmod: {VAULT_RULE}: Operation not permitted", "continuing with the core operation")
        result, meta, *_ = self.run_monitor()
        self.assertEqual((result["exit_code"], meta["status"], result["denials"]["count"]), (0, "done", 1))

    def test_a_failed_run_keeps_the_evidence_too(self):
        self.succeed_after(refused(VAULT_RULE), code=3)
        result, meta, *_ = self.run_monitor()
        self.assertEqual((result["exit_code"], meta["status"], result["denials"]["count"]), (3, "failed", 1))

    def test_a_clean_run_gets_no_denial_field_and_no_warning(self):
        self.succeed_after("a harmless warning")
        result, meta, *_ = self.run_monitor()
        self.assertNotIn("denials", result)
        self.assertNotIn("denials", meta)
        self.assertNotIn("denial", self.notes())
        self.assertNotIn("denied", self.wakes())

    def test_source_code_echoed_by_the_worker_is_not_a_denial(self):
        self.succeed_after("except (ProcessLookupError, PermissionError):", "raise PermissionError(path)",
                           "Permission denied is only a phrase here")
        result, *_ = self.run_monitor()
        self.assertNotIn("denials", result)


if __name__ == "__main__":
    unittest.main()
