"""Tests for Butler display adapter and weekly health & model-cost report (REQ-003, DEC-003, DEC-004, DEC-008, DEC-009)."""
from __future__ import annotations

import datetime as dt
import json
import shutil
import socket
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from butler_core.adapters.display import DisplayClient, present_card
from butler_core.diagnostics import Diagnostics
from butler_core.store import Store, dumps
from butler_core.weekly_report import (
    DISPLAY_MARKDOWN_LIMIT,
    DISPLAY_TITLE_LIMIT,
    TELEGRAM_TEXT_LIMIT,
    WeeklyReportService,
    default_config,
    parse_codex_tokens_from_text,
    render_display_card,
    render_telegram_text,
)


class _UnixDisplayServer:
    """Minimal AF_UNIX JSON-line test server implementing the ambient.sock display protocol."""

    def __init__(self, handler):
        # macOS limits AF_UNIX socket paths to 104 bytes; use a short temp dir under /tmp.
        self.tmpdir = Path(tempfile.mkdtemp(prefix="disp-", dir="/tmp"))
        self.sock_path = self.tmpdir / "a.sock"
        self.handler = handler
        self.received: list[dict] = []
        self._stop = threading.Event()
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(self.sock_path))
        self._server.listen(8)
        self._server.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                with conn.makefile("rb") as stream:
                    line = stream.readline(1_000_000)
                if not line:
                    continue
                req = json.loads(line.decode("utf-8"))
                self.received.append(req)
                reply = self.handler(req)
                if reply is not None:
                    conn.sendall(json.dumps(reply).encode("utf-8") + b"\n")

    def close(self):
        self._stop.set()
        try:
            self._server.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        shutil.rmtree(self.tmpdir, ignore_errors=True)


def _create_empty_codex_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE threads(
            id TEXT PRIMARY KEY,
            created_at INTEGER,
            updated_at INTEGER,
            source TEXT,
            originator TEXT,
            model_provider TEXT,
            model TEXT,
            cwd TEXT,
            tokens_used INTEGER
        )
        """
    )
    conn.commit()
    conn.close()


def _create_empty_openclaw_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE gateway_boot_lifecycle(
            boot_id TEXT PRIMARY KEY,
            pid INTEGER,
            started_at_ms INTEGER,
            completed_at_ms INTEGER,
            outcome TEXT,
            startup_reason TEXT,
            reason TEXT
        );
        CREATE TABLE cron_run_receipts(
            cursor_id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT,
            agent_id TEXT,
            status TEXT,
            started_at_ms INTEGER,
            finished_at_ms INTEGER,
            error_text TEXT
        );
        CREATE TABLE acp_sessions(
            session_key TEXT PRIMARY KEY,
            agent TEXT,
            backend TEXT,
            last_activity_at INTEGER,
            updated_at INTEGER
        );
        """
    )
    conn.commit()
    conn.close()


def _create_empty_butler_agent_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE session_nodes(
            session_key TEXT PRIMARY KEY,
            current_session_id TEXT,
            entry_json TEXT,
            updated_at INTEGER
        );
        CREATE TABLE session_windows(
            session_id TEXT PRIMARY KEY,
            session_key TEXT,
            updated_at INTEGER,
            acp_owned INTEGER DEFAULT 0,
            model_provider TEXT,
            model TEXT
        );
        """
    )
    conn.commit()
    conn.close()


class DisplayAdapterTest(unittest.TestCase):
    def test_present_replace_and_no_such_card_fallback(self):
        cards: dict[str, dict] = {}
        counter = [0]

        def handle(req):
            self.assertEqual(req["command"], "display")
            args = req["args"]
            replaces = args.get("replaces")
            if replaces is not None:
                if replaces not in cards:
                    return {"result": {"shown": False, "refused": "replaces: no such card"}}
                del cards[replaces]
            counter[0] += 1
            cid = f"card-{counter[0]}"
            cards[cid] = args
            return {"result": {"shown": True, "id": cid}}

        server = _UnixDisplayServer(handle)
        self.addCleanup(server.close)
        client = DisplayClient(socket_path=server.sock_path, timeout=5.0)

        # 1. Fresh card
        r1 = client.present({"kind": "text", "title": "Weekly", "markdown": "Hello"})
        self.assertEqual(r1, {"shown": True, "id": "card-1", "replaced": False, "error": None})

        # 2. Replace existing card
        r2 = client.present({"kind": "text", "title": "Weekly", "markdown": "Updated"}, replaces="card-1")
        self.assertEqual(r2, {"shown": True, "id": "card-2", "replaced": True, "error": None})

        # 3. Replace vanished card -> automatic single retry without replaces
        r3 = client.present({"kind": "text", "title": "Weekly", "markdown": "After restart"}, replaces="card-gone")
        self.assertEqual(r3, {"shown": True, "id": "card-3", "replaced": False, "error": None})
        self.assertEqual(len(server.received), 4)
        self.assertEqual(server.received[2]["args"]["replaces"], "card-gone")
        self.assertNotIn("replaces", server.received[3]["args"])

    def test_no_such_card_in_top_level_error_also_retries(self):
        calls = []

        def handle(req):
            calls.append(req["args"])
            if "replaces" in req["args"]:
                return {"error": "replaces: no such card"}
            return {"result": {"shown": True, "id": "card-new"}}

        server = _UnixDisplayServer(handle)
        self.addCleanup(server.close)
        res = present_card({"kind": "text", "title": "T", "markdown": "M"}, replaces="old-id", socket_path=server.sock_path)
        self.assertEqual(res, {"shown": True, "id": "card-new", "replaced": False, "error": None})
        self.assertEqual(len(calls), 2)

    def test_refusal_and_unavailable_socket_never_raise(self):
        def handle(_req):
            return {"result": {"shown": False, "refused": "quiet hours"}}

        server = _UnixDisplayServer(handle)
        self.addCleanup(server.close)
        client = DisplayClient(socket_path=server.sock_path, timeout=5.0)
        refused = client.present({"kind": "text", "title": "T", "markdown": "M"}, replaces="old")
        self.assertFalse(refused["shown"])
        self.assertIn("quiet hours", refused["error"])
        # Non-replaces refusal must NOT retry
        self.assertEqual(len(server.received), 1)

        missing = DisplayClient(socket_path=server.tmpdir / "missing.sock", timeout=1.0).present(
            {"kind": "text", "title": "T", "markdown": "M"}
        )
        self.assertFalse(missing["shown"])
        self.assertIsNone(missing["id"])
        self.assertTrue(missing["error"])


class WeeklyReportBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="weekly-report-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Anchor clock at Sunday 2026-12-06 10:00 America/Chicago (CST = UTC-6)
        self.tz = ZoneInfo("America/Chicago")
        self.now_dt = dt.datetime(2026, 12, 6, 10, 0, 0, tzinfo=self.tz)
        self.now = self.now_dt.timestamp()
        self.clock_val = [self.now]
        self.clock = lambda: self.clock_val[0]

        self.store = Store(self.tmp / "state", reserve=0, clock=self.clock)
        self.addCleanup(self.store.close)
        self.diagnostics = Diagnostics(self.store, clock=self.clock)

        self.home = self.tmp / "home"
        self.cfg = default_config(home=self.home)
        self.cfg["data_volume"] = str(self.tmp)

        # Create clean empty sources by default so tests opt into data or unavailability
        Path(self.cfg["dispatches_dir"]).mkdir(parents=True, exist_ok=True)
        (Path(self.cfg["butler_runs_dir"]) / "news-video").mkdir(parents=True, exist_ok=True)
        Path(self.cfg["bamberg_runs_dir"]).mkdir(parents=True, exist_ok=True)
        Path(self.cfg["cron_runs_dir"]).mkdir(parents=True, exist_ok=True)
        Path(self.cfg["gateway_log"]).parent.mkdir(parents=True, exist_ok=True)
        Path(self.cfg["gateway_log"]).write_text("", encoding="utf-8")
        Path(self.cfg["gateway_archive_dir"]).mkdir(parents=True, exist_ok=True)
        Path(self.cfg["cost_log"]).parent.mkdir(parents=True, exist_ok=True)
        Path(self.cfg["cost_log"]).write_text("", encoding="utf-8")
        _create_empty_codex_db(Path(self.cfg["codex_db"]))
        _create_empty_openclaw_db(Path(self.cfg["openclaw_db"]))
        _create_empty_butler_agent_db(Path(self.cfg["butler_agent_db"]))

        self.fake_disk = lambda _path: {"total": 1000 * 1024**3, "used": 800 * 1024**3, "free": 200 * 1024**3}
        self.fake_ps = lambda: (
            "  PID    RSS      ELAPSED COMMAND\n"
            "  101 512000   1-02:00:00 /opt/homebrew/bin/node /opt/homebrew/lib/node_modules/openclaw/gateway\n"
            "  102  65536     04:10:00 /usr/bin/python3 -m butler_core.cli daemon\n"
            "  103 204800     04:09:00 /usr/bin/python3 -m butler_ambient.cli\n"
            "  999  10240     00:01:00 /bin/sleep 60\n"
        )

    def make_service(self, **kwargs):
        return WeeklyReportService(
            self.store,
            self.diagnostics,
            lambda: dict(self.cfg),
            disk_sampler=kwargs.pop("disk_sampler", self.fake_disk),
            process_sampler=kwargs.pop("process_sampler", self.fake_ps),
            clock=kwargs.pop("clock", self.clock),
            **kwargs,
        )

    def write_dispatch(self, name: str, *, backend: str, model: str, task_kind: str,
                       started_at: float, finished_at: float, exit_code: int = 0,
                       estimated_cost_usd: float = 0.0, input_tokens: int = 0,
                       output_tokens: int = 0, total_tokens: int | None = None,
                       stderr_text: str = "") -> Path:
        folder = Path(self.cfg["dispatches_dir"]) / name
        folder.mkdir(parents=True, exist_ok=True)
        meta = {
            "dispatch_id": name,
            "backend": backend,
            "model": model,
            "task_kind": task_kind,
            "project_path": self.cfg["butler_workspaces"][0],
            "started_at_ts": int(started_at),
            "status": "done" if exit_code == 0 else "failed",
        }
        result = {
            "exit_code": exit_code,
            "duration_sec": round(finished_at - started_at, 2),
            "finished_at_ts": int(finished_at),
            "estimated_cost_usd": estimated_cost_usd,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        if total_tokens is not None:
            result["total_tokens"] = total_tokens
        (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
        if stderr_text:
            (folder / "stderr.log").write_text(stderr_text, encoding="utf-8")
        return folder


class CleanupInvarianceAndDedupTest(WeeklyReportBase):
    """DEC-003 & REQ-003 AC 8-9: counts identical before cleanup, with both sources, and after deletion."""

    def test_counts_identical_before_overlap_and_after_early_deletion(self):
        t1 = self.now - 3 * 86400
        t2 = self.now - 2 * 86400
        t3 = self.now - 1 * 86400

        # Retained dispatches: 1 Claude succeeded (also in cost.jsonl & operations), 1 Codex failed (stderr tokens)
        d1 = self.write_dispatch(
            "20261203-100000-aaaaaa",
            backend="claude",
            model="claude-sonnet-5",
            task_kind="video",
            started_at=t1 - 600,
            finished_at=t1,
            exit_code=0,
            estimated_cost_usd=12.5,
            input_tokens=100_000,
            output_tokens=20_000,
        )
        d2 = self.write_dispatch(
            "20261204-100000-bbbbbb",
            backend="codex",
            model="gpt-6.1-sol",
            task_kind="research",
            started_at=t2 - 300,
            finished_at=t2,
            exit_code=1,
            stderr_text="some work\ntokens used\n42,500\n",
        )

        # Matching cost.jsonl line for d1 (must NOT double-count against d1)
        Path(self.cfg["cost_log"]).write_text(
            json.dumps({
                "ts": dt.datetime.fromtimestamp(t1 + 2, dt.timezone.utc).isoformat().replace("+00:00", "Z"),
                "job_kind": "dispatch:video",
                "source": "dispatch:claude",
                "provider": "claude",
                "model": "anthropic/claude-sonnet-5",
                "input_tokens": 100_000,
                "output_tokens": 20_000,
                "estimated_usd": 12.5,
            }) + "\n",
            encoding="utf-8",
        )

        # Matching operations row for d1 (must NOT double-count against d1)
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO operations(id,kind,persona,params,params_hash,target,idempotency_key,"
                "state,attempts,max_attempts,created_at,updated_at,finished_at,correlation,source,result,receipt) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "op-disp-1", "dispatch.claude", "butler",
                    dumps({"dispatch_id": d1.name, "backend": "claude", "task_kind": "video"}),
                    "h1", "workspace", "k-disp-1", "succeeded", 1, 3,
                    t1 - 600, t1, t1, "corr-1", "core",
                    dumps({"dispatch_id": d1.name, "estimated_cost_usd": 12.5}), d1.name,
                ),
            )

        # Butler runs: 1 direct run (succeeded) + 2 news-video runs (1 succeeded, 1 failed)
        b_direct = Path(self.cfg["butler_runs_dir"]) / "research-2026-12-03"
        b_direct.mkdir()
        (b_direct / "result.json").write_text(json.dumps({"outcome": "succeeded", "finished_at_ts": int(t1)}))

        b_nv1 = Path(self.cfg["butler_runs_dir"]) / "news-video" / "daily-2026-12-04-morning"
        b_nv1.mkdir()
        (b_nv1 / "run.json").write_text(json.dumps({"status": "rendered", "rendered_at": dt.datetime.fromtimestamp(t2, self.tz).isoformat()}))
        (b_nv1 / "SUCCESS").write_text("ok")

        b_nv2 = Path(self.cfg["butler_runs_dir"]) / "news-video" / "daily-2026-12-05-evening"
        b_nv2.mkdir()
        (b_nv2 / "run.json").write_text(json.dumps({"status": "failed", "finished_at_ts": int(t3)}))

        # Bamberg runs: 2 runs (1 succeeded, 1 failed)
        bam1 = Path(self.cfg["bamberg_runs_dir"]) / "bamberg-news-2026-12-04-morning"
        bam1.mkdir()
        (bam1 / "run.json").write_text(json.dumps({"status": "rendered", "rendered_at": dt.datetime.fromtimestamp(t2, self.tz).isoformat()}))

        bam2 = Path(self.cfg["bamberg_runs_dir"]) / "bamberg-news-2026-12-05-evening"
        bam2.mkdir()
        (bam2 / "run.json").write_text(json.dumps({"status": "error", "finished_at_ts": int(t3)}))

        svc = self.make_service()

        # Phase 1: BEFORE cleanup (folders only)
        before = svc.generate()
        self.assertEqual(before["dispatches"]["total"], 2)
        self.assertEqual(before["dispatches"]["succeeded"], 1)
        self.assertEqual(before["dispatches"]["failed"], 1)
        self.assertEqual(before["runs"]["butler"], {"total": 3, "succeeded": 2, "failed": 1, "other": 0})
        self.assertEqual(before["runs"]["bamberg"], {"total": 2, "succeeded": 1, "failed": 1, "other": 0})
        self.assertEqual(before["models"]["families"]["claude"]["runs"], 1)
        self.assertEqual(before["models"]["families"]["claude"]["estimated_usd"], 12.5)
        self.assertEqual(before["models"]["families"]["codex"]["runs"], 1)
        self.assertEqual(before["models"]["families"]["codex"]["total_tokens"], 42500)

        # Phase 2: Save durable reporting_records WHILE retained folders STILL EXIST
        records = [
            (
                f"dispatch:{d1.name}", "dispatch", "succeeded", t1, self.now, str(d1),
                dumps({
                    "dispatch_id": d1.name, "backend": "claude", "model": "claude-sonnet-5",
                    "task_kind": "video", "started_at": t1 - 600, "finished_at": t1,
                    "input_tokens": 100_000, "output_tokens": 20_000, "estimated_cost_usd": 12.5,
                }),
            ),
            (
                f"dispatch:{d2.name}", "dispatch", "failed", t2, self.now, str(d2),
                dumps({
                    "dispatch_id": d2.name, "backend": "codex", "model": "gpt-6.1-sol",
                    "task_kind": "research", "started_at": t2 - 300, "finished_at": t2,
                    "total_tokens": 42500, "exit_code": 1,
                }),
            ),
            (f"butler_run:{b_direct.name}", "butler_run", "succeeded", t1, self.now, str(b_direct), "{}"),
            (f"butler_run:{b_nv1.name}", "butler_run", "succeeded", t2, self.now, str(b_nv1), "{}"),
            (f"butler_run:{b_nv2.name}", "butler_run", "failed", t3, self.now, str(b_nv2), "{}"),
            (f"bamberg_run:{bam1.name}", "bamberg_run", "succeeded", t2, self.now, str(bam1), "{}"),
            (f"bamberg_run:{bam2.name}", "bamberg_run", "failed", t3, self.now, str(bam2), "{}"),
        ]
        with self.store.transaction(guard=False) as db:
            db.executemany(
                "INSERT INTO reporting_records(stable_id,kind,outcome,occurred_at,saved_at,source_path,meta) "
                "VALUES(?,?,?,?,?,?,?)",
                records,
            )

        both = svc.generate()
        self.assertEqual(both["dispatches"], before["dispatches"])
        self.assertEqual(both["runs"], before["runs"])
        self.assertEqual(both["models"]["families"]["claude"], before["models"]["families"]["claude"])
        self.assertEqual(both["models"]["families"]["codex"], before["models"]["families"]["codex"])

        # Phase 3: Delete ALL run & dispatch folders (simulating age + early 2 GB-cap deletion)
        for folder in (d1, d2, b_direct, b_nv1, b_nv2, bam1, bam2):
            shutil.rmtree(folder)

        after = svc.generate()
        self.assertEqual(after["dispatches"], before["dispatches"])
        self.assertEqual(after["runs"], before["runs"])
        self.assertEqual(after["models"]["families"]["claude"], before["models"]["families"]["claude"])
        self.assertEqual(after["models"]["families"]["codex"], before["models"]["families"]["codex"])


class UnresolvedOperationsPersistenceTest(WeeklyReportBase):
    """REQ-003 AC 10: pending approvals and uncertain operations survive folder deletion until resolved."""

    def test_pending_and_uncertain_survive_folder_deletion_until_status_changes(self):
        old_ts = self.now - 10 * 86400  # Even older than the 7-day rolling window!
        folder = self.write_dispatch(
            "20261126-100000-cccccc",
            backend="claude",
            model="claude-sonnet-5",
            task_kind="code",
            started_at=old_ts,
            finished_at=old_ts + 60,
        )

        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO operations(id,kind,persona,params,params_hash,target,idempotency_key,"
                "state,attempts,max_attempts,created_at,updated_at,correlation,source) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "op-appr-1", "youtube.publish", "butler", dumps({"folder": str(folder)}), "h1",
                    "yt", "k-appr-1", "awaiting_approval", 0, 3, old_ts, old_ts, "c1", "core",
                ),
            )
            db.execute(
                "INSERT INTO operations(id,kind,persona,params,params_hash,target,idempotency_key,"
                "state,attempts,max_attempts,created_at,updated_at,correlation,source) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "op-unc-1", "mail.send", "butler", dumps({"folder": str(folder)}), "h2",
                    "mail", "k-unc-1", "needs_reconciliation", 1, 3, old_ts + 3600, old_ts + 3600, "c2", "core",
                ),
            )
            db.execute(
                "INSERT INTO deliveries(id,recipient,channel,persona,kind,content,idempotency_key,"
                "attempts,state,created_at,updated_at,correlation) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "del-unc-1", "telegram:1001", "telegram:butler", "butler", "status", "hi",
                    "k-del-1", 1, "uncertain", old_ts + 7200, old_ts + 7200, "c3",
                ),
            )

        # Delete the associated folder on disk
        shutil.rmtree(folder)

        svc = self.make_service()
        r1 = svc.generate()
        self.assertEqual(r1["pending_approvals"]["count"], 1)
        self.assertEqual(r1["pending_approvals"]["by_kind"], {"youtube.publish": 1})
        self.assertGreaterEqual(r1["pending_approvals"]["oldest_age_hours"], 239.0)
        self.assertEqual(r1["uncertain_operations"]["operations_count"], 1)
        self.assertEqual(r1["uncertain_operations"]["deliveries_count"], 1)
        self.assertEqual(r1["uncertain_operations"]["total_count"], 2)

        # Resolve them -> they must disappear from subsequent weekly reports
        with self.store.transaction(guard=False) as db:
            db.execute("UPDATE operations SET state='succeeded' WHERE id='op-appr-1'")
            db.execute("UPDATE operations SET state='succeeded' WHERE id='op-unc-1'")
            db.execute("UPDATE deliveries SET state='sent' WHERE id='del-unc-1'")

        r2 = svc.generate()
        self.assertEqual(r2["pending_approvals"]["count"], 0)
        self.assertEqual(r2["uncertain_operations"]["total_count"], 0)


class CodexAndModelAccountingTest(WeeklyReportBase):
    """DEC-004, DEC-009, REQ-003 AC 2-5: Butler-scoped Codex usage, zero vs missing vs incomplete, gaps, cost unavailable."""

    def test_butler_codex_scope_dedup_acp_gap_and_claude_estimate(self):
        t1 = self.now - 3 * 86400
        t2 = self.now - 2 * 86400
        t3 = self.now - 1 * 86400

        # 1. Butler Codex dispatch with tokens in stderr.log (and placeholder 0s in result.json)
        self.write_dispatch(
            "20261203-120000-111111",
            backend="codex",
            model="gpt-6.1-sol",
            task_kind="research",
            started_at=t1 - 200,
            finished_at=t1,
            input_tokens=0,
            output_tokens=0,
            stderr_text="log output\ntokens used\n55,127\n",
        )
        # 2. Butler Codex dispatch with total_tokens already persisted in result.json
        self.write_dispatch(
            "20261204-120000-222222",
            backend="codex",
            model="gpt-6.1-sol",
            task_kind="architecture",
            started_at=t2 - 120,
            finished_at=t2,
            total_tokens=12_000,
        )

        # Populate codex_db with Butler-workspace codex_exec AND personal threads that MUST be excluded
        conn = sqlite3.connect(self.cfg["codex_db"])
        butler_ws = self.cfg["butler_workspaces"][0]
        bamberg_ws = self.cfg["butler_workspaces"][1]
        conn.executemany(
            "INSERT INTO threads(id,created_at,updated_at,source,originator,model_provider,model,cwd,tokens_used) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            [
                # Overlaps dispatch 1 -> deduplicated against dispatch 1!
                ("thr-overlap", int(t1 - 195), int(t1 - 2), "exec", "codex_exec", "openai", "gpt-6.1-sol", butler_ws, 55127),
                # Standalone Butler-workspace codex_exec -> INCLUDED!
                ("thr-standalone", int(t3 - 100), int(t3), "exec", "codex_exec", "openai", "gpt-6.1-sol", bamberg_ws, 30000),
                # Personal Codex Desktop in unrelated repo -> EXCLUDED!
                ("thr-desktop", int(t3 - 500), int(t3 - 400), "vscode", "Codex Desktop", "openai", "gpt-6.1-sol", "/Users/boris/Projects/PersonalApp", 999999),
                # Personal codex-tui even inside butler workspace -> EXCLUDED!
                ("thr-tui", int(t3 - 600), int(t3 - 550), "cli", "codex-tui", "openai", "gpt-6.1-sol", butler_ws, 888888),
                # codex_exec in unrelated personal repo -> EXCLUDED!
                ("thr-other-exec", int(t3 - 700), int(t3 - 650), "exec", "codex_exec", "openai", "gpt-6.1-sol", "/Users/boris/Projects/UnrelatedRepo", 777777),
            ],
        )
        conn.commit()
        conn.close()

        # Populate butler_agent_db: 1 explicit OpenClaw Codex session + 1 unattributed ACP session
        aconn = sqlite3.connect(self.cfg["butler_agent_db"])
        aconn.execute(
            "INSERT INTO session_nodes(session_key,current_session_id,entry_json,updated_at) VALUES(?,?,?,?)",
            (
                "agent:butler:cron:codex-1",
                "sess-codex-1",
                json.dumps({"modelProvider": "openai-codex", "model": "gpt-6.1-sol", "totalTokens": 4000}),
                int(t3 * 1000),
            ),
        )
        aconn.execute(
            "INSERT INTO session_nodes(session_key,current_session_id,entry_json,updated_at) VALUES(?,?,?,?)",
            (
                "agent:butler:telegram:direct:1001",
                "sess-acp-1",
                json.dumps({"totalTokens": 25000}),
                int(t3 * 1000),
            ),
        )
        aconn.execute(
            "INSERT INTO session_windows(session_id,session_key,updated_at,acp_owned,model_provider,model) VALUES(?,?,?,?,?,?)",
            ("sess-acp-1", "agent:butler:telegram:direct:1001", int(t3 * 1000), 1, None, None),
        )
        aconn.commit()
        aconn.close()

        # Claude spend in cost.jsonl
        Path(self.cfg["cost_log"]).write_text(
            json.dumps({
                "ts": dt.datetime.fromtimestamp(t2, dt.timezone.utc).isoformat().replace("+00:00", "Z"),
                "job_kind": "dispatch:video",
                "source": "dispatch:claude",
                "provider": "claude",
                "model": "anthropic/claude-sonnet-5",
                "input_tokens": 50_000,
                "output_tokens": 10_000,
                "estimated_usd": 4.25,
            }) + "\n",
            encoding="utf-8",
        )

        report = self.make_service().generate()
        codex = report["models"]["families"]["codex"]
        claude = report["models"]["families"]["claude"]

        self.assertEqual(codex["scope"], "butler-owned")
        self.assertEqual(codex["runs"], 4)  # 2 dispatches + 1 standalone codex_exec + 1 OpenClaw Codex session
        self.assertEqual(codex["total_tokens"], 55_127 + 12_000 + 30_000 + 4_000)
        self.assertEqual(codex["usage_status"], "observed")
        self.assertEqual(codex["cost_status"], "unavailable")
        self.assertIsNone(codex["estimated_usd"])
        self.assertEqual(codex["sources"]["excluded_non_butler_threads"], 3)
        self.assertTrue(any("ACP" in gap for gap in codex["coverage_gaps"]))

        self.assertEqual(claude["cost_status"], "estimate")
        self.assertEqual(claude["cost_basis"], "public-rate estimate")
        self.assertEqual(claude["estimated_usd"], 4.25)

        card = render_display_card(report)
        tg = render_telegram_text(report)
        for text in (card["markdown"], tg):
            self.assertIn("public-rate estimate", text)
            self.assertIn("unavailable", text.lower())
            self.assertIn("101,127", text)
            self.assertIn("ACP", text)

    def test_observed_zero_vs_missing_vs_incomplete_codex_usage(self):
        # Case 1: Observed zero (all Butler Codex sources readable, 0 runs)
        r_zero = self.make_service().generate()
        codex_zero = r_zero["models"]["families"]["codex"]
        self.assertEqual(codex_zero["usage_status"], "observed_zero")
        self.assertEqual(codex_zero["runs"], 0)
        self.assertEqual(codex_zero["total_tokens"], 0)
        self.assertEqual(codex_zero["cost_status"], "unavailable")
        self.assertIn("observed zero", render_display_card(r_zero)["markdown"].lower())
        self.assertIn("observed zero", render_telegram_text(r_zero).lower())

        # Case 2: Missing usage data (Codex run exists but lacks token count)
        t1 = self.now - 86400
        self.write_dispatch(
            "20261205-100000-dddddd",
            backend="codex",
            model="gpt-6.1-sol",
            task_kind="research",
            started_at=t1 - 60,
            finished_at=t1,
            input_tokens=0,
            output_tokens=0,
            stderr_text="completed without token summary\n",
        )
        r_missing_tok = self.make_service().generate()
        codex_mt = r_missing_tok["models"]["families"]["codex"]
        self.assertEqual(codex_mt["usage_status"], "missing")
        self.assertEqual(codex_mt["runs"], 1)
        self.assertIsNone(codex_mt["total_tokens"])
        self.assertIn("missing data", render_display_card(r_missing_tok)["markdown"].lower())
        self.assertIn("missing data", render_telegram_text(r_missing_tok).lower())

        # Case 3: Incomplete usage data (1 run with tokens + 1 run without tokens)
        self.write_dispatch(
            "20261205-110000-eeeeee",
            backend="codex",
            model="gpt-6.1-sol",
            task_kind="research",
            started_at=t1 + 60,
            finished_at=t1 + 120,
            stderr_text="tokens used\n9,500\n",
        )
        r_incomplete = self.make_service().generate()
        codex_inc = r_incomplete["models"]["families"]["codex"]
        self.assertEqual(codex_inc["usage_status"], "incomplete")
        self.assertEqual(codex_inc["runs"], 2)
        self.assertEqual(codex_inc["runs_with_tokens"], 1)
        self.assertEqual(codex_inc["runs_missing_tokens"], 1)
        self.assertEqual(codex_inc["total_tokens"], 9500)
        self.assertIn("incomplete", render_display_card(r_incomplete)["markdown"].lower())
        self.assertIn("incomplete", render_telegram_text(r_incomplete).lower())

        # Case 4: Missing because Codex DB sources are unavailable (with 0 dispatches)
        shutil.rmtree(self.cfg["dispatches_dir"])
        Path(self.cfg["dispatches_dir"]).mkdir()
        Path(self.cfg["codex_db"]).unlink()
        r_unavail = self.make_service().generate()
        self.assertEqual(r_unavail["models"]["families"]["codex"]["usage_status"], "missing")
        self.assertIsNone(r_unavail["models"]["families"]["codex"]["total_tokens"])


class HealthMetricsPartialFailureAndSecurityTest(WeeklyReportBase):
    def test_cron_dedup_failed_and_empty_across_all_sources(self):
        t1 = self.now - 2 * 86400
        t2 = self.now - 1 * 86400
        t3 = self.now - 3600

        # Same run (job-ok, t1) present in core_db, openclaw_db, and migrated jsonl -> counted ONCE!
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO cron_runs(key,job,run_at,agent,status,duration_ms,observed_at,task) VALUES(?,?,?,?,?,?,?,?)",
                (f"cron:job-ok:{int(t1 * 1000)}", "job-ok", t1, "butler", "ok", 500, self.now, None),
            )
            db.execute(
                "INSERT INTO cron_runs(key,job,run_at,agent,status,duration_ms,observed_at,task) VALUES(?,?,?,?,?,?,?,?)",
                (f"cron:job-fail:{int(t2 * 1000)}", "job-fail", t2, "butler", "error", 900, self.now, None),
            )

        oconn = sqlite3.connect(self.cfg["openclaw_db"])
        oconn.execute(
            "INSERT INTO cron_run_receipts(job_id,agent_id,status,started_at_ms,finished_at_ms,error_text) VALUES(?,?,?,?,?,?)",
            ("job-ok", "butler", "ok", int(t1 * 1000), int((t1 + 1) * 1000), None),
        )
        oconn.execute(
            "INSERT INTO cron_run_receipts(job_id,agent_id,status,started_at_ms,finished_at_ms,error_text) VALUES(?,?,?,?,?,?)",
            ("job-timeout", "butler", "timeout", int((t2 + 60) * 1000), int((t2 + 120) * 1000), "timed out"),
        )
        oconn.commit()
        oconn.close()

        # Migrated jsonl file containing duplicate of job-ok + 2 empty runs (phrase and explicit status)
        (Path(self.cfg["cron_runs_dir"]) / "jobs.jsonl.migrated").write_text(
            "\n".join([
                json.dumps({"action": "finished", "jobId": "job-ok", "runAtMs": int(t1 * 1000), "status": "ok", "summary": "done"}),
                json.dumps({"action": "finished", "jobId": "job-empty-1", "runAtMs": int(t3 * 1000), "status": "ok",
                            "summary": "Agent couldn't generate a response"}),
                json.dumps({"action": "finished", "jobId": "job-empty-2", "runAtMs": int((t3 + 60) * 1000),
                            "status": "empty", "empty_response": True}),
            ]) + "\n",
            encoding="utf-8",
        )

        report = self.make_service().generate()
        cron = report["cron_runs"]
        self.assertEqual(cron["total"], 5)
        self.assertEqual(cron["ok"], 1)
        self.assertEqual(cron["failed"], 2)
        self.assertEqual(cron["empty"], 2)

    def test_gateway_restarts_correlation_archive_and_unknown_causes(self):
        t1 = self.now - 3 * 86400  # Correlated watchdog + SIGTERM + lifecycle boot -> 1 restart with watchdog cause
        t2 = self.now - 2 * 86400  # Unexplained lifecycle boot -> 1 restart with cause 'unknown'
        t3 = self.now - 1 * 86400  # Rotated log 'restarting (reason: stopped)' + archived tslog shutdown

        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO diagnostics(at,correlation,kind,detail) VALUES(?,?,?,?)",
                (t1 - 120, None, "watchdog.channel.reason", dumps({"key": "whatsapp:default", "reason": "status=405"})),
            )
            db.execute(
                "INSERT INTO diagnostics(at,correlation,kind,detail) VALUES(?,?,?,?)",
                (t1, None, "watchdog.channel.restart", dumps({"ok": True, "detail": "restarted"})),
            )

        oconn = sqlite3.connect(self.cfg["openclaw_db"])
        oconn.execute(
            "INSERT INTO gateway_boot_lifecycle(boot_id,pid,started_at_ms,outcome,startup_reason,reason) VALUES(?,?,?,?,?,?)",
            ("boot-1", 100, int((t1 + 5) * 1000), "ready", None, None),
        )
        oconn.execute(
            "INSERT INTO gateway_boot_lifecycle(boot_id,pid,started_at_ms,outcome,startup_reason,reason) VALUES(?,?,?,?,?,?)",
            ("boot-2", 200, int(t2 * 1000), "ready", None, None),
        )
        oconn.commit()
        oconn.close()

        iso_t1 = dt.datetime.fromtimestamp(t1 + 2, self.tz).isoformat()
        iso_t3 = dt.datetime.fromtimestamp(t3, self.tz).isoformat()
        Path(self.cfg["gateway_log"]).write_text(
            f"{iso_t1} [gateway] received SIGTERM; shutting down\n",
            encoding="utf-8",
        )
        # Rotated gateway.log.1
        Path(self.cfg["gateway_log"] + ".1").write_text(
            f"{iso_t3} [health-monitor] [telegram:butler] health-monitor: restarting (reason: stopped)\n",
            encoding="utf-8",
        )
        # Archived tslog JSONL in gateway_archive_dir
        iso_t4 = dt.datetime.fromtimestamp(t3 + 300, self.tz).isoformat()
        (Path(self.cfg["gateway_archive_dir"]) / "openclaw-2026-12-05.log").write_text(
            json.dumps({"time": iso_t4, "0": "gateway", "1": "health-monitor: restarting"}) + "\n",
            encoding="utf-8",
        )

        report = self.make_service().generate()
        gw = report["gateway_restarts"]
        self.assertEqual(gw["total"], 4)
        self.assertEqual(gw["unknown_causes"], 2)  # boot-2 + archived restarting without reason
        self.assertEqual(gw["causes"]["unknown"], 2)
        self.assertIn("reason: stopped", gw["causes"])
        self.assertTrue(any("status=405" in c for c in gw["causes"]))

        self.assertIn("unknown", render_display_card(report)["markdown"])
        self.assertIn("unknown", render_telegram_text(report))

    def test_partial_source_failure_still_delivers_available_metrics(self):
        # Break disk, process sampler, openclaw_db, codex_db, and cost_log
        Path(self.cfg["openclaw_db"]).unlink()
        Path(self.cfg["codex_db"]).unlink()
        Path(self.cfg["cost_log"]).unlink()

        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO operations(id,kind,persona,params,params_hash,target,idempotency_key,"
                "state,attempts,max_attempts,created_at,updated_at,correlation,source) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "op-p1", "mail.send", "butler", "{}", "h", "mail", "k-p1",
                    "awaiting_approval", 0, 3, self.now - 1800, self.now - 1800, "c", "core",
                ),
            )

        tg_sent = []
        disp_sent = []
        svc = self.make_service(
            disk_sampler=lambda _p: (_ for _ in ()).throw(OSError("volume offline")),
            process_sampler=lambda: (_ for _ in ()).throw(TimeoutError("ps timed out")),
            send_telegram=lambda text, key=None: tg_sent.append((key, text)) or {"ok": True},
            present_display=lambda card, replaces=None: disp_sent.append(card) or {"shown": True, "id": "c-1", "replaced": False, "error": None},
        )

        result = svc.deliver()
        report = result["report"]
        self.assertTrue(result["telegram"]["sent"])
        self.assertTrue(result["display"]["shown"])
        self.assertEqual(report["disk"]["status"], "unavailable")
        self.assertEqual(report["processes"]["status"], "unavailable")
        self.assertEqual(report["pending_approvals"]["count"], 1)

        unavail_names = {item["source"] for item in report["unavailable_sources"]}
        for expected in ("disk", "processes", "cost_log", "codex_db"):
            self.assertIn(expected, unavail_names)

        # Both rendered outputs identify unavailable sources and still include available metrics
        for text in (disp_sent[0]["markdown"], tg_sent[0][1]):
            self.assertIn("1 pending", text)
            self.assertIn("Unavailable Sources", text)
            self.assertIn("disk", text)
            self.assertIn("codex_db", text)

    def test_secrets_and_raw_logs_never_leak_to_display_or_telegram(self):
        secrets = [
            "sk-proj-SUPERSECRETKEY1234567890",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig123456",
            "123456789:AAHfakeTelegramBotToken1234567890abcd",
            "ghp_FakeGitHubSecretToken1234567890abcdef",
            "MySuperSecretApiKey987654",
            "sk-live-ProcessSecret99999999999",
            "RAW_LOG_LINE_SENSITIVE_BODY_XYZ",
        ]
        t1 = self.now - 3600
        iso_t1 = dt.datetime.fromtimestamp(t1, self.tz).isoformat()
        Path(self.cfg["gateway_log"]).write_text(
            f"{iso_t1} [debug] {secrets[6]} api_key={secrets[4]} Bearer {secrets[1]}\n"
            f"{iso_t1} [health-monitor] health-monitor: restarting (reason: auth fail {secrets[0]} {secrets[2]} {secrets[3]})\n",
            encoding="utf-8",
        )
        ps_with_secret = (
            "  PID    RSS      ELAPSED COMMAND\n"
            f"  201 102400     02:00:00 /opt/homebrew/bin/ngrok http 18789 --authtoken {secrets[5]}\n"
        )
        svc = self.make_service(process_sampler=lambda: ps_with_secret)
        report = svc.generate()
        card = render_display_card(report)
        tg = render_telegram_text(report)

        self.assertLessEqual(len(card["title"]), DISPLAY_TITLE_LIMIT)
        self.assertLessEqual(len(card["markdown"]), DISPLAY_MARKDOWN_LIMIT)
        self.assertLessEqual(len(tg), TELEGRAM_TEXT_LIMIT)
        # Telegram text must NOT contain markdown tables
        self.assertNotIn("| ---", tg)
        self.assertNotIn("|---", tg)

        for secret in secrets:
            self.assertNotIn(secret, card["title"])
            self.assertNotIn(secret, card["markdown"])
            self.assertNotIn(secret, tg)


class DualDeliveryAndScheduleTest(WeeklyReportBase):
    def test_dual_delivery_same_period_and_display_failure_does_not_block_telegram(self):
        tg_calls = []
        disp_calls = []

        # 1. Display down -> Telegram MUST still succeed
        svc_down = self.make_service(
            send_telegram=lambda text, key=None: tg_calls.append((key, text)) or {"id": "tg-1"},
            present_display=lambda card, replaces=None: {"shown": False, "id": None, "replaced": False, "error": "ConnectionRefusedError: down"},
        )
        res1 = svc_down.deliver()
        self.assertTrue(res1["telegram"]["sent"])
        self.assertFalse(res1["display"]["shown"])
        self.assertIn("ConnectionRefusedError", res1["display"]["error"])
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(svc_down.latest()["period_key"], res1["period_key"])
        self.assertIsNotNone(svc_down.latest()["display_error"])

        # 2. Both channels up via real AF_UNIX DisplayClient -> identical period & metrics + replaces chain
        def handle(req):
            disp_calls.append(req["args"])
            return {"result": {"shown": True, "id": f"card-{len(disp_calls)}"}}

        server = _UnixDisplayServer(handle)
        self.addCleanup(server.close)
        client = DisplayClient(socket_path=server.sock_path)

        tg_calls.clear()
        svc_up = self.make_service(
            send_telegram=lambda text, key=None: tg_calls.append((key, text)) or {"id": "tg-2"},
            present_display=client.present,
        )
        res2 = svc_up.deliver(trigger="manual")
        self.assertTrue(res2["telegram"]["sent"])
        self.assertTrue(res2["display"]["shown"])
        self.assertEqual(res2["display"]["id"], "card-1")
        self.assertEqual(self.store.meta("weekly_report_card_id"), "card-1")

        # Verify identical period label & key on both Butler display and Telegram
        period_label = res2["report"]["period_label"]
        period_key = res2["report"]["period_key"]
        self.assertIn(period_label, disp_calls[0]["markdown"])
        self.assertIn(period_key, disp_calls[0]["markdown"])
        self.assertIn(period_label, tg_calls[0][1])
        self.assertIn(period_key, tg_calls[0][1])

        # Second delivery replaces card-1
        res3 = svc_up.deliver(trigger="manual")
        self.assertEqual(disp_calls[1]["replaces"], "card-1")
        self.assertEqual(res3["display"]["id"], "card-2")
        self.assertTrue(res3["display"]["replaced"])
        self.assertEqual(len(svc_up.history(limit=5)), 1)  # same period_key upserted cleanly

    def test_weekly_schedule_sunday_10_chicago_once_per_week(self):
        delivered = []
        svc = self.make_service(
            send_telegram=lambda text, key=None: delivered.append(("tg", key)) or {"ok": True},
            present_display=lambda card, replaces=None: delivered.append(("disp", card["title"])) or {"shown": True, "id": "c-1", "replaced": False, "error": None},
        )

        # Saturday 2026-12-05 10:00 America/Chicago -> must NOT trigger
        self.clock_val[0] = dt.datetime(2026, 12, 5, 10, 0, tzinfo=self.tz).timestamp()
        self.assertIsNone(svc.maybe_run())
        self.assertEqual(delivered, [])

        # Sunday 2026-12-06 09:59 America/Chicago -> must NOT trigger
        self.clock_val[0] = dt.datetime(2026, 12, 6, 9, 59, tzinfo=self.tz).timestamp()
        self.assertIsNone(svc.maybe_run())
        self.assertEqual(delivered, [])

        # Mid-week manual delivery earlier in the week must NOT prevent Sunday's scheduled delivery
        self.clock_val[0] = dt.datetime(2026, 12, 2, 15, 0, tzinfo=self.tz).timestamp()
        svc.deliver(trigger="manual")
        delivered.clear()

        # Sunday 2026-12-06 10:00 America/Chicago -> MUST trigger
        self.clock_val[0] = dt.datetime(2026, 12, 6, 10, 0, tzinfo=self.tz).timestamp()
        first = svc.maybe_run()
        self.assertIsNotNone(first)
        self.assertEqual(first["period_key"], "2026-W49")
        self.assertEqual(len(delivered), 2)

        # Sunday 2026-12-06 10:15 America/Chicago (same week) -> must NOT re-trigger
        self.clock_val[0] = dt.datetime(2026, 12, 6, 10, 15, tzinfo=self.tz).timestamp()
        self.assertIsNone(svc.maybe_run())
        self.assertEqual(len(delivered), 2)

        # Next Sunday 2026-12-13 10:00 America/Chicago -> MUST trigger for 2026-W50
        self.clock_val[0] = dt.datetime(2026, 12, 13, 10, 0, tzinfo=self.tz).timestamp()
        second = svc.maybe_run()
        self.assertIsNotNone(second)
        self.assertEqual(second["period_key"], "2026-W50")
        self.assertEqual(len(svc.history(limit=10)), 2)

        # Disabled config -> must NOT trigger on following Sunday
        self.cfg["enabled"] = False
        self.clock_val[0] = dt.datetime(2026, 12, 20, 10, 0, tzinfo=self.tz).timestamp()
        self.assertIsNone(svc.maybe_run())

    def test_parse_codex_tokens_helper(self):
        self.assertEqual(parse_codex_tokens_from_text("done\ntokens used\n55,127\n"), 55127)
        self.assertEqual(parse_codex_tokens_from_text("tokens used: 1,234,567"), 1234567)
        self.assertIsNone(parse_codex_tokens_from_text("no token line here"))

    def test_display_exception_and_telegram_exception_are_isolated(self):
        tg_seen = []
        disp_seen = []

        # Display raises -> Telegram STILL delivers and error is stored cleanly
        svc1 = self.make_service(
            send_telegram=lambda text, key=None: tg_seen.append((key, text)) or {"ok": True},
            present_display=lambda card, replaces=None: (_ for _ in ()).throw(RuntimeError("display crashed")),
        )
        r1 = svc1.deliver(trigger="manual")
        self.assertTrue(r1["telegram"]["sent"])
        self.assertFalse(r1["display"]["shown"])
        self.assertIn("RuntimeError", r1["display"]["error"])
        self.assertEqual(len(tg_seen), 1)

        # Telegram raises -> Display STILL presents cleanly
        svc2 = self.make_service(
            send_telegram=lambda text, key=None: (_ for _ in ()).throw(OSError("tg unreachable")),
            present_display=lambda card, replaces=None: disp_seen.append(card) or {"shown": True, "id": "c-99", "replaced": False, "error": None},
        )
        r2 = svc2.deliver(trigger="manual")
        self.assertFalse(r2["telegram"]["sent"])
        self.assertIn("OSError", r2["telegram"]["error"])
        self.assertTrue(r2["display"]["shown"])
        self.assertEqual(r2["display"]["id"], "c-99")
        self.assertEqual(len(disp_seen), 1)

    def test_partial_2gb_cap_deletion_and_codex_thread_enrichment(self):
        # 3 Butler runs: oldest deleted early under 2GB cap (record only), middle in BOTH, newest retained only
        times = [self.now - 5 * 86400, self.now - 3 * 86400, self.now - 1 * 86400]
        folders = []
        for idx, ts in enumerate(times):
            f = Path(self.cfg["butler_runs_dir"]) / "news-video" / f"daily-run-{idx}"
            f.mkdir()
            (f / "run.json").write_text(json.dumps({"status": "rendered", "finished_at_ts": int(ts)}))
            folders.append(f)

        # Codex dispatch missing stderr tokens, enriched by overlapping codex_exec thread (no double count!)
        t_codex = self.now - 2 * 86400
        self.write_dispatch(
            "20261204-090000-abcdef",
            backend="codex",
            model="gpt-6.1-sol",
            task_kind="documentation",
            started_at=t_codex - 90,
            finished_at=t_codex,
            input_tokens=0,
            output_tokens=0,
            stderr_text="",
        )
        conn = sqlite3.connect(self.cfg["codex_db"])
        conn.execute(
            "INSERT INTO threads(id,created_at,updated_at,source,originator,model_provider,model,cwd,tokens_used) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("thr-enrich", int(t_codex - 85), int(t_codex - 1), "exec", "codex_exec", "openai", "gpt-6.1-sol",
             self.cfg["butler_workspaces"][0], 18500),
        )
        conn.commit()
        conn.close()

        svc = self.make_service()
        before = svc.generate()
        self.assertEqual(before["runs"]["butler"]["total"], 3)
        self.assertEqual(before["models"]["families"]["codex"]["runs"], 1)
        self.assertEqual(before["models"]["families"]["codex"]["total_tokens"], 18500)
        self.assertEqual(before["models"]["families"]["codex"]["usage_status"], "observed")

        # Save records for oldest & middle, delete ONLY oldest (partial 2 GB cap cleanup)
        with self.store.transaction(guard=False) as db:
            for idx in (0, 1):
                db.execute(
                    "INSERT INTO reporting_records(stable_id,kind,outcome,occurred_at,saved_at,source_path,meta) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (f"butler_run:{folders[idx].name}", "butler_run", "succeeded", times[idx], self.now, str(folders[idx]), "{}"),
                )
        shutil.rmtree(folders[0])

        after = svc.generate()
        self.assertEqual(after["runs"]["butler"], before["runs"]["butler"])

    def test_oversized_report_respects_length_limits(self):
        report = self.make_service().generate()
        report["coverage_gaps"] = [f"Coverage gap #{i}: " + ("x" * 120) for i in range(100)]
        report["unavailable_sources"] = [{"source": f"src_{i}", "reason": "y" * 120} for i in range(100)]
        card = render_display_card(report)
        tg = render_telegram_text(report)
        self.assertLessEqual(len(card["title"]), DISPLAY_TITLE_LIMIT)
        self.assertLessEqual(len(card["markdown"]), DISPLAY_MARKDOWN_LIMIT)
        self.assertLessEqual(len(tg), TELEGRAM_TEXT_LIMIT)


if __name__ == "__main__":
    unittest.main()
