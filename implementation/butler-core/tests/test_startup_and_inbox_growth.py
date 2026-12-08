"""BUG-028: non-blocking System 1 startup loading, structured core.log timings, store indexes,
and bounded O(1) inbox buffer operations for tg-userbot.

Both pure unit tests and library harness tests run on any clean checkout using the tracked
``implementation/butler-core/workspace/lib/inbox.py`` copied into a temporary workspace
(never modifying live files or live ``buffer.jsonl``) and compare unpatched control
behaviour against the assertion-guarded patch.
"""
from __future__ import annotations

import builtins
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from butler_core import daemon, system1
from butler_core.client import Client
from butler_core.routing import Shadow
from butler_core.server import Server
from butler_core.service import Core
from butler_core.store import MIGRATIONS, Store
from support import TRACKED_WORKSPACE, CoreCase, assert_tracked_files, base_config
from test_dispatch import substitute_any

TRACKED_INBOX = TRACKED_WORKSPACE / "lib/inbox.py"
CLIENT_FILE = Path(__file__).resolve().parents[1] / "butler_core/client.py"
PATCH_FILE = Path(__file__).resolve().parents[1] / "workspace/patches/inbox_bounded_buffer.py"

_patch_spec = importlib.util.spec_from_file_location("inbox_bounded_buffer", PATCH_FILE)
inbox_patch = importlib.util.module_from_spec(_patch_spec)
_patch_spec.loader.exec_module(inbox_patch)

UTC_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def short_dir(prefix="bc-b28-"):
    # AF_UNIX socket paths are limited to 104 bytes on macOS.
    return Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))


class _FakeEncoded:
    ids = [1, 2, 3]
    attention_mask = [1, 1, 1]


class _FakeTokenizer:
    def encode(self, text):
        return _FakeEncoded()


class _FakeSession:
    def run(self, _outputs, _inputs):
        # 9 category logits (general=index 8 highest), 5 difficulty logits (d2 highest)
        return ([[0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.0]], [[0.0, 2.0, 0.0, 0.0, 0.0]])


class SlowFakeRouterModel(system1.RouterModel):
    """RouterModel double whose artifact load sleeps without requiring onnxruntime."""

    def __init__(self, directory, *, delay=0.5, fail=False, lazy=True):
        super().__init__(directory, lazy=lazy)
        self.delay = delay
        self.fail = fail
        self.load_calls = 0
        self.load_started = threading.Event()
        self.allow_finish = threading.Event()
        if delay is not None:
            self.allow_finish.set()

    def _load_artifacts(self):
        self.load_calls += 1
        self.load_started.set()
        if self.delay:
            time.sleep(self.delay)
        self.allow_finish.wait(5)
        if self.fail:
            raise OSError("simulated load failure")
        return {"temperatures": {"category": 1.0, "difficulty": 1.0}}, _FakeTokenizer(), _FakeSession()


class System1AsyncLoadTest(CoreCase):
    def test_lazy_load_returns_none_when_weights_missing(self):
        self.assertIsNone(system1.lazy_load(self.tmp / "no-such-model"))
        self.assertIsNone(system1.load(self.tmp / "no-such-model", eager=False))

    def test_lazy_load_skips_onnx_import_until_background_start(self):
        model_dir = self.tmp / "router"
        model_dir.mkdir()
        (model_dir / "model.gq.onnx").write_bytes(b"placeholder")
        model = system1.lazy_load(model_dir)
        self.assertIsNotNone(model)
        self.assertFalse(model.available())
        health = model.health()
        self.assertFalse(health["available"])
        self.assertFalse(health["loading"])
        self.assertIsNone(health["error"])
        with self.assertRaises(RuntimeError):
            model.predict("hello")

    def test_background_load_is_non_blocking_for_shadow_and_health(self):
        model = SlowFakeRouterModel(self.tmp, delay=0.0, lazy=True)
        model.allow_finish.clear()
        shadow = Shadow(self.core.store, self.core.config, model=model, clock=self.clock)

        t1 = model.start_loading()
        t2 = model.start_loading()
        self.assertIsNotNone(t1)
        self.assertIs(t1, t2)
        self.assertTrue(model.load_started.wait(2))

        # While loading in background, available(), health(), and Shadow.observe() never block.
        started = time.monotonic()
        self.assertFalse(model.available())
        health = model.health()
        self.assertEqual((health["available"], health["loading"]), (False, True))
        self.assertIsNone(shadow.observe("ev-during-load", "привет", "system2", background=False))
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(self.core.store.one("SELECT COUNT(*) FROM shadow")[0], 0)

        # Let background load finish; shadow then records predictions cleanly.
        model.allow_finish.set()
        self.assertTrue(model.wait_loaded(timeout=5))
        self.assertEqual(model.load_calls, 1)
        self.assertTrue(model.available())
        done_health = model.health()
        self.assertEqual((done_health["available"], done_health["loading"]), (True, False))
        self.assertIsNotNone(done_health["load_ms"])
        if importlib.util.find_spec("numpy") is not None:
            shadow.observe("ev-after-load", "привет", "system2", background=False)
            rows = self.core.store.query("SELECT predicted, actual FROM shadow")
            self.assertEqual([tuple(r) for r in rows], [("general/d2", "system2")])

    def test_failed_background_load_is_silent_and_records_error(self):
        model = SlowFakeRouterModel(self.tmp, delay=0.01, fail=True, lazy=True)
        model.start_loading()
        self.assertFalse(model.wait_loaded(timeout=5))
        self.assertFalse(model.available())
        health = model.health()
        self.assertEqual((health["available"], health["loading"], health["error"]), (False, False, "OSError"))
        self.assertIsNone(model.start_loading())

    def test_concurrent_eager_available_loads_once(self):
        model = SlowFakeRouterModel(self.tmp, delay=0.05, lazy=False)
        results = []
        threads = [threading.Thread(target=lambda: results.append(model.available())) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(results, [True, True, True, True])
        self.assertEqual(model.load_calls, 1)


class DaemonStartupTest(unittest.TestCase):
    def test_daemon_run_does_not_block_on_slow_shadow_model_and_emits_ts_and_phases(self):
        root = short_dir("bc-run-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "bootstrap-config.json").write_text(json.dumps(base_config(operations={})))
        slow_model = SlowFakeRouterModel(root / "model", delay=0.5, lazy=True)
        stop_event = threading.Event()
        stdout = io.StringIO()
        started_at = None
        started_event = threading.Event()

        class TrackingWriter(io.StringIO):
            def write(self, s):
                nonlocal started_at
                n = super().write(s)
                if '"core.started"' in self.getvalue() and not started_event.is_set():
                    started_at = time.monotonic()
                    started_event.set()
                return n

        stdout = TrackingWriter()

        with mock.patch.object(daemon, "shadow_model", return_value=slow_model), \
             mock.patch.object(daemon, "adapters", return_value={}):
            began = time.monotonic()

            def run_daemon():
                with contextlib.redirect_stdout(stdout):
                    daemon.run(root, stop_event=stop_event)

            thread = threading.Thread(target=run_daemon, daemon=True)
            thread.start()
            self.assertTrue(started_event.wait(5), "core.started was not emitted")
            startup_elapsed = started_at - began
            # Must open socket & finish recovery long before the 0.5s model load finishes!
            self.assertLess(startup_elapsed, 0.35, f"startup blocked on shadow model ({startup_elapsed:.3f}s)")
            self.assertFalse(slow_model.available(), "model should still be loading in the background")

            # Socket is live immediately while model warms in the background.
            pong = Client(root / "core.sock").call("ping")
            self.assertTrue(pong.get("ok"))

            # Background load completes afterwards without holding up startup.
            self.assertTrue(slow_model.wait_loaded(timeout=5))
            self.assertTrue(slow_model.available())
            self.assertEqual(slow_model.load_calls, 1)

            stop_event.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())

        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual([entry["event"] for entry in lines], ["core.started", "core.stopped"])
        started, stopped = lines
        self.assertRegex(started["ts"], UTC_ISO_RE)
        self.assertRegex(stopped["ts"], UTC_ISO_RE)
        self.assertIn("seconds", started)
        self.assertLess(started["seconds"], 0.35)
        self.assertTrue(started["shadow_async"])
        self.assertEqual(set(started["phases_ms"]), {"build", "server", "recovery"})
        for phase, ms in started["phases_ms"].items():
            self.assertGreaterEqual(ms, 0.0, phase)
        self.assertIn("recovered", started)
        self.assertIn("version", started)
        self.assertEqual(started["pid"], os.getpid())
        self.assertEqual(stopped["pid"], os.getpid())


class StoreIndexAndRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="butler-idx-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _plan(self, store, sql, params=()):
        return " | ".join(r["detail"] for r in store.query("EXPLAIN QUERY PLAN " + sql, params))

    def test_query_plans_use_indexes_for_reconciliations_history_and_cron_runs(self):
        store = Store(self.tmp, reserve=0)
        self.addCleanup(store.close)
        self.assertEqual(store.schema_version, len(MIGRATIONS))

        reconcile_plan = self._plan(store, "SELECT COUNT(*), MAX(at) FROM reconciliations WHERE operation=?", ("op-1",))
        self.assertIn("USING COVERING INDEX reconciliations_operation", reconcile_plan)

        history_plan = self._plan(store, "SELECT at,state,reason FROM task_history WHERE task=? ORDER BY rowid", ("tk-1",))
        self.assertIn("USING INDEX task_history_task", history_plan)

        cron_plan = self._plan(store, "SELECT * FROM cron_runs WHERE job=? AND status='running' AND ABS(run_at-?)<10",
                               ("job-a", 100.0))
        self.assertIn("USING INDEX cron_runs_job_status", cron_plan)

        for name, sql in (
            ("ops.dispatching", "SELECT id FROM operations WHERE state='dispatching'"),
            ("ops.running", "SELECT id FROM operations WHERE state='running'"),
            ("deliveries.sending", "SELECT id FROM deliveries WHERE state='sending'"),
        ):
            plan = self._plan(store, sql)
            self.assertIn("USING INDEX", plan, f"{name}: {plan}")

    def test_v4_store_migrates_cleanly_to_current_schema_preserving_rows(self):
        db_path = self.tmp / "core.sqlite3"
        conn = sqlite3.connect(db_path)
        for i in range(4):
            for stmt in MIGRATIONS[i].split(";"):
                if stmt.strip():
                    conn.execute(stmt)
        conn.execute("PRAGMA user_version=4")
        conn.execute("INSERT INTO task_history VALUES('tk-old', 1.0, 'accepted', NULL)")
        conn.execute("INSERT INTO reconciliations VALUES('rc-old', 'op-old', 2.0, 'unknown', '{}')")
        conn.execute("INSERT INTO cron_runs VALUES('cr-old', 'job-1', 3.0, 'butler', 'running', NULL, 3.0, 'tk-old')")
        conn.commit()
        conn.close()

        store = Store(self.tmp, reserve=0)
        self.addCleanup(store.close)
        self.assertEqual(store.schema_version, len(MIGRATIONS))
        self.assertEqual(store.one("SELECT COUNT(*) FROM task_history WHERE task='tk-old'")[0], 1)
        self.assertEqual(store.one("SELECT COUNT(*) FROM reconciliations WHERE operation='op-old'")[0], 1)
        self.assertEqual(store.one("SELECT COUNT(*) FROM cron_runs WHERE job='job-1' AND status='running'")[0], 1)
        self.assertIn("reconciliations_operation",
                      self._plan(store, "SELECT COUNT(*), MAX(at) FROM reconciliations WHERE operation=?", ("op-old",)))

    def test_recovery_and_indexed_lookups_stay_fast_with_thousands_of_rows(self):
        core = Core(self.tmp / "state", adapters={}, transports={}, reserve=0)
        v = core.config.propose(base_config(operations={}), "test")["version"]
        core.config.activate(v, "test")
        with core.store.transaction(guard=False) as db:
            db.executemany(
                "INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(f"tk-{i:05d}", "chat", f"goal {i}", "telegram:1", "butler", "succeeded",
                  1000.0 + i, 1001.0 + i, None, 1, "telegram:butler:1", None, f"c-{i}", None, "telegram:butler")
                 for i in range(3000)],
            )
            db.executemany(
                "INSERT INTO task_history VALUES(?,?,?,?)",
                [(f"tk-{i:05d}", 1000.0 + i + step, state, None)
                 for i in range(3000) for step, state in ((0, "accepted"), (1, "succeeded"))],
            )
            db.executemany(
                "INSERT INTO operations(id,kind,persona,principal,task,step,params,params_hash,target,"
                "idempotency_key,export,state,attempts,max_attempts,created_at,updated_at,correlation,source)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,3,?,?,?,?)",
                [(f"op-{i:05d}", "test.write", "butler", "agent:butler", f"tk-{i:05d}", None, "{}", "h", "t",
                  f"k-{i:05d}", "{}", "succeeded", 1000.0 + i, 1001.0 + i, f"c-{i}", "cli")
                 for i in range(2000)],
            )
            db.executemany(
                "INSERT INTO reconciliations VALUES(?,?,?,?,?)",
                [(f"rc-{i:05d}", f"op-{i:05d}", 1002.0 + i, "done", "{}") for i in range(2000)],
            )
        core.store.close()
        core.ingest_store.close()

        reopened = Core(self.tmp / "state", adapters={}, transports={}, reserve=0)
        self.addCleanup(reopened.stop)
        began = time.monotonic()
        recovery = reopened.start(workers=False)
        elapsed = time.monotonic() - began
        self.assertEqual(recovery["tasks"], 3000)
        self.assertLess(elapsed, 0.5, f"recovery on 3000 tasks took {elapsed:.3f}s")
        task = reopened.tasks.get("tk-02999", history=True)
        self.assertEqual(len(task["history"]), 2)


class InboxPatchScriptTest(unittest.TestCase):
    """Pure unit tests for workspace/patches/inbox_bounded_buffer.py; needs nothing installed."""

    H1, H2, H3, H4, H5 = (pair[0] for pair in inbox_patch.HUNKS)
    SOURCE = (
        "from __future__ import annotations\n"
        "import json\nfrom pathlib import Path\nfrom typing import Optional\n"
        "INBOX_DIR = Path('/tmp')\nBUFFER = INBOX_DIR / 'buffer.jsonl'\n"
        "CATCH_UP_LIMIT = 50\n"
        + H1
        + "\ndef _within_age(ts, days=3): return True\n"
        + H2
        + "\ndef _core(): return None\ndef core_switched(): return False\ndef _admit(c, r, k='message'): return True\n"
        + H3
        + "    return 0\n"
        + "def buffer_message(platform, source_id, text):\n"
        + "    key = 'k'\n    row = {'key': key}\n"
        + H4
        + "\ndef mark_processed(keys) -> int:\n"
        + "    keyset = set(keys)\n    rows = _read_buffer()\n    n = 0\n"
        + H5
        + "\ndef prune(keep_days: int = 7) -> int:\n    return 0\n"
    )

    def test_patch_compiles_is_idempotent_and_reverts(self):
        self.assertEqual(inbox_patch.state(self.SOURCE), "needed")
        once = inbox_patch.apply_patch(self.SOURCE)
        compile(once, "inbox.py", "exec")
        self.assertEqual(inbox_patch.state(once), "patched")
        self.assertEqual(inbox_patch.apply_patch(once), once)
        self.assertEqual(inbox_patch.revert(once), self.SOURCE)

    def test_changed_shape_is_refused_and_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "inbox.py"
            changed = self.SOURCE.replace("BUFFER.read_text().splitlines()", "BUFFER.read_text().split('\\n')")
            target.write_text(changed)
            with self.assertRaises(inbox_patch.UnexpectedShape):
                inbox_patch.write_patched(target)
            self.assertEqual(target.read_text(), changed)
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["inbox.py"])
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(inbox_patch.main(["--target", str(target), "--apply"]), 2)

    def test_partly_patched_file_is_refused(self):
        half = self.SOURCE.replace(inbox_patch.HUNKS[0][0], inbox_patch.HUNKS[0][1])
        with self.assertRaises(inbox_patch.UnexpectedShape):
            inbox_patch.state(half)
        with self.assertRaises(inbox_patch.UnexpectedShape):
            inbox_patch.apply_patch(half)

    def test_apply_creates_bug028_backup_and_refuses_to_overwrite_it(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "inbox.py"
            target.write_text(self.SOURCE)
            target.chmod(0o640)
            today = dt.date(2026, 12, 7)
            backup = inbox_patch.write_patched(target, today=today)
            self.assertEqual(backup.name, "inbox.py.bak-bug028-2026-12-07")
            self.assertEqual(backup.read_text(), self.SOURCE)
            self.assertEqual(inbox_patch.state(target.read_text()), "patched")
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            self.assertIsNone(inbox_patch.write_patched(target, today=today))
            target.write_text(self.SOURCE)
            with self.assertRaises(inbox_patch.UnexpectedShape):
                inbox_patch.write_patched(target, today=today)

    def test_cli_exit_codes_and_read_only_default(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "inbox.py"
            target.write_text(self.SOURCE)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(inbox_patch.main(["--target", str(target)]), 1)
            self.assertEqual(target.read_text(), self.SOURCE)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(inbox_patch.main(["--target", str(target), "--apply"]), 0)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(inbox_patch.main(["--target", str(target)]), 0)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(inbox_patch.main(["--target", str(Path(folder) / "missing.py")]), 2)

    def test_installed_library_has_expected_shape(self):
        assert_tracked_files(TRACKED_INBOX)
        text = TRACKED_INBOX.read_text()
        self.assertEqual(inbox_patch.state(text), "patched")
        self.assertEqual(inbox_patch.apply_patch(inbox_patch.revert(text)), text)


def _load_temp_inbox(root: Path, *, patched: bool, core_client_stub=None):
    """Copy tracked lib/inbox.py into a temp workspace, optionally apply/revert patch, and import."""
    assert_tracked_files(TRACKED_INBOX)
    ws = (root / ("ws_patched" if patched else "ws_control")).resolve()
    (ws / "lib").mkdir(parents=True, exist_ok=True)
    raw = TRACKED_INBOX.read_text()
    base = inbox_patch.revert(raw)
    source = inbox_patch.apply_patch(base) if patched else base
    source = substitute_any(
        source,
        (
            'WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"',
            'WORKSPACE = Path("/Users/boris/.openclaw/workspace-butler")',
        ),
        f'WORKSPACE = Path("{ws}")',
    )
    target = ws / "lib/inbox.py"
    target.write_text(source)
    (ws / "lib/__init__.py").write_text("")
    if core_client_stub is not None:
        (ws / "lib/butler_core_client.py").write_text(core_client_stub)

    mod_name = f"_test_inbox_{'patched' if patched else 'control'}_{abs(hash(str(ws)))}"
    spec = importlib.util.spec_from_file_location(mod_name, target)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return ws, mod


def _seed_buffer(path: Path, count: int, *, base_ts: dt.datetime, processed: bool = True,
                 core_admitted: bool = True, prefix: str = "seed"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for i in range(count):
            ts = (base_ts - dt.timedelta(seconds=i)).isoformat(timespec="seconds")
            row = {
                "key": f"telegram:-100{prefix}:{i}",
                "platform": "telegram",
                "source_id": f"-100{prefix}",
                "source_title": "Synthetic Chat",
                "sender": "User",
                "from_self": False,
                "ts": ts,
                "text": f"Synthetic message payload #{i} " + ("x" * 200),
                "link": "",
                "processed": processed,
                "buffered_at": ts,
                "core_admitted": core_admitted,
            }
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


class _StubCoreClient:
    """In-process butler_core_client stand-in with controllable reachability."""

    def __init__(self, *, enabled=True, reachable=True):
        self.enabled = enabled
        self.reachable = reachable
        self.events = []

    def switched(self, scenario):
        return self.enabled and scenario == "ingest"

    def Client(self):
        parent = self

        class _C:
            def call_waiting(self, method, wait, **params):
                if not parent.reachable:
                    raise ConnectionRefusedError("core down")
                parent.events.append((method, params["event"]))
                return {"ok": True}

        return _C()


class InboxGrowthHarnessTest(unittest.TestCase):
    """Control vs patched tests against a temporary copy of tracked lib/inbox.py."""

    def setUp(self):
        assert_tracked_files(TRACKED_INBOX)
        self.tmp = Path(tempfile.mkdtemp(prefix="inbox-growth-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _wire_stub(self, mod, stub):
        mod._core = lambda: stub
        return stub

    def test_control_vs_patched_steady_state_zero_rereads_and_low_allocations(self):
        now = dt.datetime.now()
        _, control = _load_temp_inbox(self.tmp, patched=False)
        _, patched = _load_temp_inbox(self.tmp, patched=True)
        self._wire_stub(control, _StubCoreClient(enabled=True, reachable=True))
        self._wire_stub(patched, _StubCoreClient(enabled=True, reachable=True))

        _seed_buffer(control.BUFFER, 5000, base_ts=now, processed=True, core_admitted=True)
        _seed_buffer(patched.BUFFER, 5000, base_ts=now, processed=True, core_admitted=True)

        # Warm patched cache once (simulates first message after tg-userbot startup).
        self.assertTrue(patched.buffer_message("telegram", "-99", "warmup", msg_id=1))
        self.assertTrue(control.buffer_message("telegram", "-99", "warmup", msg_id=1))

        def measure(mod):
            read_opens = 0
            orig_open = builtins.open
            orig_read = mod._read_buffer
            read_buffer_calls = 0

            def counting_open(file, mode="r", *args, **kwargs):
                nonlocal read_opens
                if Path(file) == mod.BUFFER and "r" in mode:
                    read_opens += 1
                return orig_open(file, mode, *args, **kwargs)

            def counting_read():
                nonlocal read_buffer_calls
                read_buffer_calls += 1
                return orig_read()

            mod._read_buffer = counting_read
            tracemalloc.start()
            try:
                with mock.patch.object(builtins, "open", side_effect=counting_open):
                    # 10 new messages + 10 duplicate messages (simulates live + _backfill)
                    for i in range(2, 12):
                        self.assertTrue(mod.buffer_message("telegram", "-99", f"msg {i}", msg_id=i))
                    for i in range(2, 12):
                        self.assertFalse(mod.buffer_message("telegram", "-99", f"msg {i}", msg_id=i))
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
                mod._read_buffer = orig_read
            return read_buffer_calls, read_opens, peak

        ctrl_reads, _ctrl_opens, ctrl_peak = measure(control)
        patch_reads, patch_opens, patch_peak = measure(patched)

        # Control re-reads the entire 5,000-line file 2x per new message + 1x per duplicate = 30 full parses.
        self.assertGreaterEqual(ctrl_reads, 30)
        # Patched does ZERO full-file reads and ZERO read opens across all 20 steady-state calls.
        self.assertEqual(patch_reads, 0)
        self.assertEqual(patch_opens, 0)
        # Peak traced allocation drops dramatically (at least 10x smaller than parsing 5k rows).
        self.assertLess(patch_peak * 10, ctrl_peak,
                        f"expected >=10x lower peak allocation (patched={patch_peak}, control={ctrl_peak})")

    def test_external_process_writes_and_rewrites_invalidate_cache_cleanly(self):
        now = dt.datetime.now()
        _, patched = _load_temp_inbox(self.tmp, patched=True)
        stub = self._wire_stub(patched, _StubCoreClient(enabled=True, reachable=True))

        self.assertTrue(patched.buffer_message("telegram", "-10", "first", msg_id=1))

        # External process appends a message with core_admitted=False directly to buffer.jsonl.
        ext_row = {
            "key": "whatsapp:1555:ext-1",
            "platform": "whatsapp",
            "source_id": "1555",
            "source_title": "WA",
            "sender": "Boris",
            "from_self": False,
            "ts": now.isoformat(timespec="seconds"),
            "text": "from another process",
            "link": "",
            "processed": False,
            "buffered_at": now.isoformat(timespec="seconds"),
            "core_admitted": False,
        }
        with open(patched.BUFFER, "a", encoding="utf-8") as f:
            f.write(json.dumps(ext_row, ensure_ascii=False) + "\n")

        # Duplicate check sees the external key immediately (no duplicate written).
        self.assertFalse(patched.buffer_message("whatsapp", "1555", "from another process", msg_id="ext-1"))

        # Next new message catches up the external process's unadmitted row automatically.
        self.assertTrue(patched.buffer_message("telegram", "-10", "second", msg_id=2))
        admitted_keys = [ev["dedup_key"] for _, ev in stub.events]
        self.assertIn("whatsapp:1555:ext-1", admitted_keys)
        rows = patched._read_buffer()
        self.assertTrue(all(r.get("core_admitted") is True for r in rows))

        # External atomic replace (e.g. butler-inbox prune removing a key) is also detected.
        tmp_replace = patched.BUFFER.with_suffix(".ext.tmp")
        kept = [r for r in rows if r["key"] != "telegram:-10:1"]
        tmp_replace.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept))
        tmp_replace.replace(patched.BUFFER)
        self.assertTrue(patched.buffer_message("telegram", "-10", "first", msg_id=1))

        # Concurrent external append between _existing_keys() and append invalidates cache cleanly.
        orig_admit = patched._admit
        injected = {"done": False}

        def admit_with_concurrent_writer(core, row, kind="message"):
            if not injected["done"]:
                injected["done"] = True
                racer = {**ext_row, "key": "whatsapp:1555:racer-1", "core_admitted": True}
                with open(patched.BUFFER, "a", encoding="utf-8") as f:
                    f.write(json.dumps(racer, ensure_ascii=False) + "\n")
            return orig_admit(core, row, kind)

        patched._admit = admit_with_concurrent_writer
        try:
            self.assertTrue(patched.buffer_message("telegram", "-10", "third", msg_id=3))
        finally:
            patched._admit = orig_admit
        self.assertIsNone(patched._cache_stat)
        self.assertFalse(patched.buffer_message("whatsapp", "1555", "from another process", msg_id="racer-1"))

    def test_core_down_then_recovery_catches_up_and_returns_to_o1(self):
        _, patched = _load_temp_inbox(self.tmp, patched=True)
        stub = self._wire_stub(patched, _StubCoreClient(enabled=True, reachable=False))

        # Buffer two messages while core is down -> both marked core_admitted=False.
        self.assertTrue(patched.buffer_message("telegram", "-20", "offline 1", msg_id=1))
        self.assertTrue(patched.buffer_message("telegram", "-20", "offline 2", msg_id=2))
        self.assertEqual(stub.events, [])
        self.assertTrue(patched._has_unadmitted())

        # Core recovers -> next buffer_message catches up both unadmitted rows and admits the new one.
        stub.reachable = True
        self.assertTrue(patched.buffer_message("telegram", "-20", "online 3", msg_id=3))
        self.assertEqual(sorted(ev["dedup_key"] for _, ev in stub.events),
                         ["telegram:-20:1", "telegram:-20:2", "telegram:-20:3"])
        self.assertFalse(patched._has_unadmitted())

        # Subsequent call does ZERO _read_buffer() calls.
        calls = 0
        orig_read = patched._read_buffer

        def count_read():
            nonlocal calls
            calls += 1
            return orig_read()

        patched._read_buffer = count_read
        try:
            self.assertTrue(patched.buffer_message("telegram", "-20", "online 4", msg_id=4))
        finally:
            patched._read_buffer = orig_read
        self.assertEqual(calls, 0)

    def test_mark_processed_auto_prunes_old_processed_rows_and_keeps_recent_and_pending(self):
        now = dt.datetime.now()
        _, patched = _load_temp_inbox(self.tmp, patched=True)
        stub = self._wire_stub(patched, _StubCoreClient(enabled=True, reachable=True))

        # Build mixed buffer: 200 old processed (>7d), 5 recent processed (2d), 3 old unprocessed, 2 fresh pending.
        rows = []
        for i in range(200):
            ts = (now - dt.timedelta(days=10, seconds=i)).isoformat(timespec="seconds")
            rows.append({"key": f"telegram:-1:oldproc-{i}", "platform": "telegram", "source_id": "-1",
                         "ts": ts, "text": "old", "processed": True, "core_admitted": True})
        for i in range(5):
            ts = (now - dt.timedelta(days=2, seconds=i)).isoformat(timespec="seconds")
            rows.append({"key": f"telegram:-1:recproc-{i}", "platform": "telegram", "source_id": "-1",
                         "ts": ts, "text": "recent", "processed": True, "core_admitted": True})
        for i in range(3):
            ts = (now - dt.timedelta(days=12, seconds=i)).isoformat(timespec="seconds")
            rows.append({"key": f"telegram:-1:oldunproc-{i}", "platform": "telegram", "source_id": "-1",
                         "ts": ts, "text": "old pending", "processed": False, "core_admitted": True})
        for i in range(2):
            ts = (now - dt.timedelta(minutes=5 + i)).isoformat(timespec="seconds")
            rows.append({"key": f"telegram:-1:fresh-{i}", "platform": "telegram", "source_id": "-1",
                         "ts": ts, "text": f"fresh {i}", "processed": False, "core_admitted": True})
        patched._write_buffer(rows)

        flipped = patched.mark_processed(["telegram:-1:fresh-0"])
        self.assertEqual(flipped, 1)

        after = patched._read_buffer()
        keys = {r["key"] for r in after}
        # All 200 old (>7d) processed rows are gone.
        self.assertFalse(any(k.startswith("telegram:-1:oldproc-") for k in keys))
        # Recent processed (<=7d), newly processed, old unprocessed, and fresh pending all survive.
        self.assertEqual(len(after), 5 + 3 + 2)
        self.assertIn("telegram:-1:fresh-0", keys)
        self.assertIn("telegram:-1:fresh-1", keys)
        self.assertIn("telegram:-1:recproc-0", keys)
        self.assertIn("telegram:-1:oldunproc-0", keys)
        # Core received message.processed for the newly marked row.
        self.assertEqual([(ev["kind"], ev["dedup_key"]) for _, ev in stub.events],
                         [("message.processed", "telegram:-1:fresh-0:processed")])

        # Explicit prune(keep_days=1) still drops the 2-day-old processed rows cleanly.
        self.assertEqual(patched.prune(keep_days=1), 5)

    def test_patched_inbox_matches_w7_end_to_end_ingest_contract(self):
        """Patched inbox.py stays 100% compatible with real butler-core over its Unix socket."""
        sockdir = short_dir("bc-ing-")
        self.addCleanup(shutil.rmtree, sockdir, ignore_errors=True)
        core = Core(self.tmp / "core-state", adapters={}, transports={}, reserve=0)
        self.addCleanup(core.stop)
        cfg = base_config(operations={})
        cfg = {**cfg, "scenarios": {**cfg["scenarios"], "ingest": {"enabled": True}}}
        ver = core.config.propose(cfg, "test")["version"]
        core.config.activate(ver, "test")
        server = Server(core, sockdir / "core.sock", classify=lambda pid: "local")
        server.start()
        self.addCleanup(server.stop)

        client_src = CLIENT_FILE.read_text().replace("AVAILABILITY_WAIT = 30.0", "AVAILABILITY_WAIT = 2.0", 1)
        ws, _ = _load_temp_inbox(self.tmp, patched=True, core_client_stub=client_src)

        def run_lib(code):
            home = self.tmp / "home"
            home.mkdir(exist_ok=True)
            env = {**os.environ, "HOME": str(home), "PYTHONPATH": str(ws),
                   "BUTLER_CORE_STATE": str(core.store.root),
                   "BUTLER_CORE_SOCKET": str(sockdir / "core.sock")}
            return subprocess.run([sys.executable, "-c", "from lib import inbox\n" + code],
                                  capture_output=True, text=True, env=env, cwd=ws, timeout=30)

        r1 = run_lib("print(inbox.buffer_message('telegram', '-1001', 'Секретный текст', sender='Анна', msg_id=9))")
        self.assertEqual((r1.returncode, r1.stdout.strip()), (0, "True"), r1.stderr)
        r2 = run_lib("print(inbox.buffer_message('telegram', '-1001', 'Секретный текст', sender='Анна', msg_id=9))")
        self.assertEqual((r2.returncode, r2.stdout.strip()), (0, "False"), r2.stderr)
        r3 = run_lib("print(inbox.mark_processed([r['key'] for r in inbox.pending()]))")
        self.assertEqual((r3.returncode, r3.stdout.strip()), (0, "1"), r3.stderr)

        events = [dict(r) for r in core.ingest_store.query("SELECT kind, privacy, payload FROM events ORDER BY rowid")]
        self.assertEqual([e["kind"] for e in events], ["message", "message.processed"])
        self.assertTrue(all("Секретный" not in e["payload"] for e in events))


if __name__ == "__main__":
    unittest.main()
