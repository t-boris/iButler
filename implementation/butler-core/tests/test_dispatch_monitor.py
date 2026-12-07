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
class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.root = short_dir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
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
        agent.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{self.ws}/wakes.log'\n")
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
                       env={**os.environ, "PYTHONPATH": str(self.ws)}, capture_output=True)
        took = time.monotonic() - started
        result = json.loads((directory / "result.json").read_text())
        meta = json.loads((directory / "meta.json").read_text())
        return result, meta, (directory / "stderr.log").read_text(), (directory / "output.log").read_text(), took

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


HOME = str(Path.home())
VAULT_RULE = f"{HOME}/Documents/KnowledgeDB/Butler/Rules/L-2026-05-26-1.md"
VAULT_NOTE = f"{HOME}/Documents/KnowledgeDB/Research/note-1234567890.md"


def refused(path):
    return f"PermissionError: [Errno 1] Operation not permitted: '{path}'"


@unittest.skipUnless(REPOSITORY_COPY.is_file() and PYTHON.exists() and (INSTALLED / "lib/cost.py").is_file(),
                     "Butler workspace not installed")
class AccessDenialTest(MonitorTest):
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
