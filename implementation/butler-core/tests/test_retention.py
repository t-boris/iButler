"""Tests for scheduled retention janitor (REQ-001, DEC-001..007)."""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import plistlib
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from butler_core.diagnostics import Diagnostics
from butler_core.retention import (
    CATEGORIES,
    DEFAULT_BUTLER_RUNS_CAP_BYTES,
    RetentionJanitor,
    activate_rules,
    default_config,
    extract_codex_tokens_from_text,
    extract_dispatch_record,
    extract_run_record,
    format_report,
    is_rule_active,
    is_rule_complete,
    rule_hash,
    save_reporting_record,
)
from butler_core.store import StorageExhausted, Store, dumps


DAY = 86400


class FakeClock:
    def __init__(self, start=1_796_800_000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


def _touch(path: Path, data: bytes | str = b"x", *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _set_mtime(path: Path, mtime: float) -> Path:
    os.utime(path, (mtime, mtime))
    return path


def _make_run_dir(
    parent: Path,
    episode_id: str,
    *,
    completed_at: float,
    published: str | None = None,
    with_intermediates: bool = True,
    video_bytes: int = 1024,
    inter_bytes: int = 4096,
    status: str = "rendered",
    corrupt_publish: bool = False,
) -> Path:
    run_dir = parent / episode_id
    run_dir.mkdir(parents=True, exist_ok=True)
    iso = dt.datetime.fromtimestamp(completed_at, dt.timezone.utc).isoformat()
    video_data = (b"V" * video_bytes)
    video_sha = hashlib.sha256(video_data).hexdigest()

    _touch(run_dir / "render" / "episode.mp4", video_data, mtime=completed_at)
    _touch(run_dir / "render" / "episode.sha256", f"{video_sha}  episode.mp4\n", mtime=completed_at)
    _touch(run_dir / "render" / "poster.jpg", b"JPG" * 32, mtime=completed_at)
    _touch(run_dir / "render" / "timeline.json", json.dumps({"scenes": 3}), mtime=completed_at)
    _touch(run_dir / "render" / "voice-notice.json", json.dumps({"sent": False}), mtime=completed_at)
    _touch(run_dir / "captions.srt", "1\n00:00:00,000 --> 00:00:02,000\nHello\n", mtime=completed_at)
    _touch(run_dir / "credits.md", "# Credits\n", mtime=completed_at)
    _touch(run_dir / "episode.json", json.dumps({"episode_id": episode_id, "topics": ["news"]}), mtime=completed_at)
    _touch(run_dir / ".butler-news-video-run.json", json.dumps({"episode_id": episode_id}), mtime=completed_at)
    if status in ("rendered", "completed", "succeeded"):
        _touch(run_dir / "SUCCESS", "ok\n", mtime=completed_at)
    _touch(
        run_dir / "run.json",
        json.dumps({
            "episode_id": episode_id,
            "status": status,
            "rendered_at": iso,
            "sha256": video_sha,
            "duration_seconds": 300.0,
            "tts_provider": "openai",
            "estimated_tts_cost_usd": 0.42,
            "scene_count": 5,
            "warnings": ["minor"],
        }),
        mtime=completed_at,
    )
    if with_intermediates:
        _touch(run_dir / "assets" / "clip1.bin", b"A" * (inter_bytes // 2), mtime=completed_at)
        _touch(run_dir / "render" / "scenes" / "s1.mp4", b"S" * (inter_bytes // 4), mtime=completed_at)
        _touch(run_dir / "render" / "attempts" / "try1.mp4", b"T" * (inter_bytes // 4), mtime=completed_at)
        _touch(run_dir / "render" / "previous-episode-old.mp4", b"P" * 256, mtime=completed_at)
        _touch(run_dir / "render" / "ep-123.concat.txt", "file 's1.mp4'\n", mtime=completed_at)
        _touch(run_dir / "render" / "resume.json", json.dumps({"step": "done"}), mtime=completed_at)

    if corrupt_publish:
        _touch(run_dir / "publish" / "youtube.json", "{not valid json", mtime=completed_at)
    elif published == "youtube":
        _touch(
            run_dir / "publish" / "youtube.json",
            json.dumps({"status": "published", "video_id": f"yt-{episode_id}", "published_at": iso}),
            mtime=completed_at,
        )
    elif published == "telegram":
        _touch(
            run_dir / "publish" / "telegram.json",
            json.dumps({"status": "published", "message_id": 42, "published_at": iso}),
            mtime=completed_at,
        )
    elif published == "pending":
        _touch(
            run_dir / "publish" / "youtube.json",
            json.dumps({"status": "uploading"}),
            mtime=completed_at,
        )
    _set_mtime(run_dir, completed_at)
    return run_dir


def _make_dispatch_dir(
    root: Path,
    dispatch_id: str,
    *,
    finished_at: float,
    status: str = "done",
    backend: str = "codex",
    model: str = "gpt-6.1-sol",
    exit_code: int = 0,
    monitor_pid: int | None = None,
    result_extra: dict | None = None,
    stderr_text: str | None = None,
    omit_meta: bool = False,
) -> Path:
    d = root / dispatch_id
    d.mkdir(parents=True, exist_ok=True)
    if not omit_meta:
        meta = {
            "dispatch_id": dispatch_id,
            "backend": backend,
            "model": model,
            "status": status,
            "task_kind": "coding",
            "prompt": "secret sk-abcdef0123456789012345 should never leak",
            "started_at_ts": finished_at - 60,
            "finished_at_ts": finished_at,
        }
        if monitor_pid is not None:
            meta["monitor_pid"] = monitor_pid
        _touch(d / "meta.json", json.dumps(meta), mtime=finished_at)
    if result_extra is not None or status in ("done", "failed", "timeout"):
        res = {
            "exit_code": exit_code,
            "duration_sec": 60.0,
            "finished_at_ts": finished_at,
            "input_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": 0.0,
        }
        if result_extra:
            res.update(result_extra)
        _touch(d / "result.json", json.dumps(res), mtime=finished_at)
    if stderr_text is not None:
        _touch(d / "stderr.log", stderr_text, mtime=finished_at)
    _touch(d / "output.log", "completed\n", mtime=finished_at)
    _set_mtime(d, finished_at)
    return d


class RetentionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="butler-retention-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state"
        self.clock = FakeClock()
        self.store = Store(self.state, reserve=0, clock=self.clock)
        self.addCleanup(self.store.close)
        self.diagnostics = Diagnostics(self.store, clock=self.clock)
        self.scenario_enabled = False
        self.cfg = default_config(home=self.home)
        self.notifications: list[tuple[str, str]] = []
        self.agent_db = self.home / ".openclaw/agents/butler/agent/openclaw-agent.sqlite"

    def make_janitor(self, *, record_saver=None, notify=None, butler_agent_db=None):
        return RetentionJanitor(
            self.store,
            self.diagnostics,
            lambda: (self.scenario_enabled, self.cfg),
            notify=notify if notify is not None else (lambda text, key: self.notifications.append((text, key))),
            clock=self.clock,
            home=self.home,
            butler_agent_db=butler_agent_db if butler_agent_db is not None else self.agent_db,
            record_saver=record_saver,
        )

    def _insert_operation(self, op_id: str, state: str, *, target: str = "test:target", params=None, result=None):
        now = self.clock()
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO operations(id, kind, persona, principal, task, step, params, params_hash, target, "
                "idempotency_key, export, receipt, state, attempts, max_attempts, created_at, updated_at, "
                "dispatched_at, finished_at, reason, approval, correlation, source, result, not_before) "
                "VALUES(?,?,?,?,NULL,NULL,?,?,?,?,NULL,NULL,?,1,3,?,?,NULL,NULL,NULL,NULL,?,?,?,NULL)",
                (
                    op_id, "test.op", "butler", "owner",
                    dumps(params or {}), "hash", target, f"idem:{op_id}",
                    state, now, now, f"corr:{op_id}", "test",
                    dumps(result) if result is not None else None,
                ),
            )

    def _insert_delivery(self, delivery_id: str, idempotency_key: str, state: str, *, updated_at: float, operation=None):
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO deliveries(id, recipient, channel, persona, kind, content, idempotency_key, "
                "task, operation, attempts, state, receipt, created_at, updated_at, first_attempt_at, "
                "gateway, day, reason, correlation, not_before) "
                "VALUES(?,?,?,?,?,?,?,NULL,?,1,?,NULL,?,?,?,NULL,NULL,NULL,?,NULL)",
                (
                    delivery_id, "owner", "telegram:butler", "butler", "notice", "msg",
                    idempotency_key, operation, state, updated_at - 60, updated_at, updated_at - 60, f"corr:{delivery_id}",
                ),
            )

    def _create_agent_db(self, nodes=(), windows=()):
        self.agent_db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.agent_db)
        try:
            con.execute(
                "CREATE TABLE session_nodes("
                "session_key TEXT PRIMARY KEY, current_session_id TEXT NOT NULL, "
                "status TEXT, archived_at INTEGER)"
            )
            con.execute(
                "CREATE TABLE session_windows("
                "session_id TEXT PRIMARY KEY, session_key TEXT NOT NULL, "
                "status TEXT, ended_at INTEGER)"
            )
            for row in nodes:
                con.execute("INSERT INTO session_nodes VALUES(?,?,?,?)", row)
            for row in windows:
                con.execute("INSERT INTO session_windows VALUES(?,?,?,?)", row)
            con.commit()
        finally:
            con.close()


class ConfigAndAuthorizationTests(RetentionTestCase):
    def test_default_config_matches_dec007_and_ships_inactive(self):
        cfg = default_config()
        self.assertEqual(cfg["time"], "03:30")
        self.assertEqual(cfg["zone"], "America/Chicago")
        self.assertEqual(cfg["butler_runs_cap_bytes"], DEFAULT_BUTLER_RUNS_CAP_BYTES)
        self.assertEqual(tuple(cfg["rules"].keys()), CATEGORIES)
        for cat, rule in cfg["rules"].items():
            self.assertFalse(rule["enabled"], cat)
            self.assertIsNone(rule["approved_hash"], cat)
            ok, reason = is_rule_complete(cat, rule)
            self.assertTrue(ok, f"{cat}: {reason}")
            active, act_reason = is_rule_active(cat, rule, True)
            self.assertFalse(active)
            self.assertEqual(act_reason, "rule inactive")
        self.assertEqual(cfg["rules"]["release_backups"]["keep_latest"], 5)
        self.assertEqual(cfg["rules"]["config_backups"]["keep_latest"], 5)
        self.assertEqual(cfg["rules"]["butler_sessions"]["retention_days"], 30)
        self.assertEqual(cfg["rules"]["delivery_dead_letters"]["age_reference"], "closed_at")

    def test_rule_hash_invalidated_on_any_rule_modification(self):
        cfg = activate_rules(default_config(home=self.home))
        for cat in CATEGORIES:
            rule = cfg["rules"][cat]
            self.assertEqual(is_rule_active(cat, rule, True), (True, "active"))
            self.assertEqual(is_rule_active(cat, rule, False), (False, "scenario disabled"))

        # Trailing slash normalizes identically
        r_slash = dict(cfg["rules"]["tmp"])
        r_slash["directory"] = r_slash["directory"] + "/"
        self.assertEqual(rule_hash(r_slash), rule_hash(cfg["rules"]["tmp"]))

        # Modifying each protected field invalidates approved_hash
        for field, mutated in (
            ("directory", str(self.home / "other")),
            ("retention_days", 7),
            ("keep_latest", 2),
            ("age_reference", "completed_at"),
            ("eligibility", "different_eligibility"),
            ("butler_runs_cap_bytes", 1024),
        ):
            copy_rule = dict(cfg["rules"]["release_backups"])
            copy_rule[field] = mutated
            active, reason = is_rule_active("release_backups", copy_rule, True)
            self.assertFalse(active, field)
            self.assertIn("modified", reason)

    def test_incomplete_rule_cannot_be_activated_and_is_skipped(self):
        cfg = default_config(home=self.home)
        cfg["rules"]["tmp"]["directory"] = ""
        with self.assertRaises(ValueError):
            activate_rules(cfg, categories=["tmp"])

        cfg["rules"]["tmp"]["directory"] = str(self.home / ".openclaw/tmp")
        cfg["rules"]["tmp"]["retention_days"] = 0
        self.assertFalse(is_rule_complete("tmp", cfg["rules"]["tmp"])[0])
        with self.assertRaises(ValueError):
            activate_rules(cfg, categories=["tmp"])

        cfg["rules"]["tmp"]["retention_days"] = True
        self.assertFalse(is_rule_complete("tmp", cfg["rules"]["tmp"])[0])

        cfg["rules"]["tmp"]["retention_days"] = 14
        cfg["rules"]["tmp"]["age_reference"] = "invalid_ref"
        self.assertFalse(is_rule_complete("tmp", cfg["rules"]["tmp"])[0])

    def test_inactive_scenario_refuses_scheduled_deletion(self):
        tmp_dir = Path(self.cfg["rules"]["tmp"]["directory"])
        old_file = _touch(tmp_dir / "old.txt", b"old", mtime=self.clock() - 30 * DAY)
        self.cfg = activate_rules(self.cfg)
        self.scenario_enabled = False
        janitor = self.make_janitor()

        res = janitor.run(trigger="scheduled")
        self.assertFalse(res["executed"])
        self.assertIn("not activated", res["reason"])
        self.assertTrue(old_file.exists())
        self.assertEqual(self.notifications, [])
        self.assertIsNone(janitor.maybe_run())

    def test_first_scheduled_run_deletes_without_prior_dry_run_dec001(self):
        tmp_dir = Path(self.cfg["rules"]["tmp"]["directory"])
        old_file = _touch(tmp_dir / "expired.tmp", b"123456", mtime=self.clock() - 20 * DAY)
        self.cfg = activate_rules(self.cfg, categories=["tmp"])
        self.scenario_enabled = True
        janitor = self.make_janitor()

        res = janitor.run(trigger="scheduled")
        self.assertTrue(res["executed"])
        self.assertFalse(old_file.exists())
        self.assertEqual(res["removed_count"], 1)
        self.assertEqual(res["removed_bytes"], 6)
        self.assertEqual(len(self.notifications), 1)
        self.assertIn("removed 1 item", self.notifications[0][0])
        # Other 9 categories were inactive and skipped safely
        self.assertEqual(len(res["inactive_categories"]), 9)
        self.assertNotIn("tmp", res["inactive_categories"])

    def test_modified_rule_blocks_deletion_until_reactivated(self):
        tmp_dir = Path(self.cfg["rules"]["tmp"]["directory"])
        old_file = _touch(tmp_dir / "old.tmp", b"abc", mtime=self.clock() - 20 * DAY)
        self.cfg = activate_rules(self.cfg, categories=["tmp"])
        # Owner edits retention_days without re-activating
        self.cfg["rules"]["tmp"]["retention_days"] = 7
        self.scenario_enabled = True
        janitor = self.make_janitor()

        res = janitor.run(trigger="scheduled", categories=["tmp"])
        self.assertTrue(res["executed"])
        self.assertEqual(res["removed_count"], 0)
        self.assertTrue(old_file.exists())
        self.assertIn("tmp", res["inactive_categories"])
        self.assertIn("modified", res["inactive_reasons"]["tmp"])

        # Re-activating permits deletion
        self.cfg = activate_rules(self.cfg, categories=["tmp"])
        res2 = janitor.run(trigger="scheduled", categories=["tmp"])
        self.assertEqual(res2["removed_count"], 1)
        self.assertFalse(old_file.exists())


class RunsAndSizeCapTests(RetentionTestCase):
    def test_published_runs_preserve_video_and_prune_intermediates_dec006(self):
        butler_nv = Path(self.cfg["rules"]["butler_runs"]["directory"]) / "news-video"
        bamberg_nv = Path(self.cfg["rules"]["bamberg_runs"]["directory"])
        old_ts = self.clock() - 20 * DAY

        b_pub = _make_run_dir(butler_nv, "daily-2026-11-01-morning", completed_at=old_ts, published="youtube")
        b_pub_clean = _make_run_dir(butler_nv, "daily-2026-11-02-morning", completed_at=old_ts, published="youtube", with_intermediates=False)
        b_unpub = _make_run_dir(butler_nv, "daily-2026-11-03-morning", completed_at=old_ts, published=None)
        _touch(butler_nv / "daily-2026-11-03-morning.render.log", "log\n", mtime=old_ts)
        _touch(butler_nv / "daily-2026-11-03-morning.render.pid", "99999999\n", mtime=old_ts)
        _touch(butler_nv / "daily-2026-11-03-morning.render.exit", "0\n", mtime=old_ts)
        b_corrupt = _make_run_dir(butler_nv, "daily-2026-11-04-morning", completed_at=old_ts, corrupt_publish=True)
        b_pending = _make_run_dir(butler_nv, "daily-2026-11-05-morning", completed_at=old_ts, published="pending")
        b_unknown = Path(self.cfg["rules"]["butler_runs"]["directory"]) / "research" / "notes"
        _touch(b_unknown / "doc.md", "research", mtime=old_ts)
        _set_mtime(b_unknown.parent, old_ts)
        b_draft = butler_nv / "drafts" / "old-draft"
        _touch(b_draft / "draft.txt", "draft", mtime=old_ts)
        _set_mtime(b_draft, old_ts)

        bam_pub = _make_run_dir(bamberg_nv, "bamberg-2026-11-01-morning", completed_at=old_ts, published="telegram")
        bam_unpub = _make_run_dir(bamberg_nv, "bamberg-2026-11-02-morning", completed_at=old_ts, published=None)

        self.cfg = activate_rules(self.cfg, categories=["butler_runs", "bamberg_runs"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["butler_runs", "bamberg_runs"])

        # Published Butler run: intermediates removed, published video & metadata preserved
        self.assertTrue((b_pub / "render" / "episode.mp4").is_file())
        self.assertTrue((b_pub / "render" / "episode.sha256").is_file())
        self.assertTrue((b_pub / "render" / "poster.jpg").is_file())
        self.assertTrue((b_pub / "render" / "timeline.json").is_file())
        self.assertTrue((b_pub / "render" / "voice-notice.json").is_file())
        self.assertTrue((b_pub / "publish" / "youtube.json").is_file())
        self.assertTrue((b_pub / "run.json").is_file())
        self.assertTrue((b_pub / "episode.json").is_file())
        self.assertTrue((b_pub / "captions.srt").is_file())
        self.assertTrue((b_pub / "credits.md").is_file())
        self.assertTrue((b_pub / "SUCCESS").is_file())
        self.assertTrue((b_pub / ".butler-news-video-run.json").is_file())
        self.assertFalse((b_pub / "assets").exists())
        self.assertFalse((b_pub / "render" / "scenes").exists())
        self.assertFalse((b_pub / "render" / "attempts").exists())
        self.assertFalse((b_pub / "render" / "previous-episode-old.mp4").exists())
        self.assertFalse((b_pub / "render" / "ep-123.concat.txt").exists())
        self.assertFalse((b_pub / "render" / "resume.json").exists())

        # Published run without intermediates skipped cleanly
        self.assertTrue(b_pub_clean.exists())
        self.assertTrue(any(s["path"] == str(b_pub_clean) and s["reason"] == "published_video_protected" for s in res["skipped"]))

        # Unpublished Butler run deleted + side-files removed + episode.json copied to .coverage-history
        self.assertFalse(b_unpub.exists())
        self.assertFalse((butler_nv / "daily-2026-11-03-morning.render.log").exists())
        self.assertFalse((butler_nv / "daily-2026-11-03-morning.render.pid").exists())
        self.assertFalse((butler_nv / "daily-2026-11-03-morning.render.exit").exists())
        self.assertTrue((butler_nv / ".coverage-history" / "daily-2026-11-03-morning.json").is_file())

        # Corrupt publish, pending publish, and unknown research/ folder preserved safely
        self.assertTrue(b_corrupt.exists())
        self.assertTrue(any(s["path"] == str(b_corrupt) and s["reason"] == "corrupt_publish_metadata" for s in res["skipped"]))
        self.assertTrue(b_pending.exists())
        self.assertTrue((b_unknown / "doc.md").is_file())
        self.assertTrue(any(s["path"] == str(b_unknown.parent) and s["reason"] == "uncertain_eligibility" for s in res["skipped"]))

        # Expired draft removed
        self.assertFalse(b_draft.exists())

        # Published Bamberg run preserved video & pruned intermediates; unpublished Bamberg run deleted
        self.assertTrue((bam_pub / "render" / "episode.mp4").is_file())
        self.assertFalse((bam_pub / "assets").exists())
        self.assertFalse(bam_unpub.exists())
        self.assertTrue((bamberg_nv / ".coverage-history" / "bamberg-2026-11-02-morning.json").is_file())

        # Durable reporting records exist for deleted runs (Butler & Bamberg)
        rows = {r["stable_id"]: dict(r) for r in self.store.query("SELECT * FROM reporting_records")}
        self.assertIn("butler_run:daily-2026-11-03-morning", rows)
        self.assertEqual(rows["butler_run:daily-2026-11-03-morning"]["outcome"], "succeeded")
        self.assertIn("bamberg_run:bamberg-2026-11-02-morning", rows)
        self.assertEqual(rows["bamberg_run:bamberg-2026-11-02-morning"]["outcome"], "succeeded")

    def test_size_cap_applies_only_to_butler_runs_oldest_first_dec002(self):
        butler_nv = Path(self.cfg["rules"]["butler_runs"]["directory"]) / "news-video"
        bamberg_nv = Path(self.cfg["rules"]["bamberg_runs"]["directory"])
        now = self.clock()

        # All runs are young (< 14d), so age-based cleanup removes none of them.
        # Butler runs total ~30 KB; set cap to 12 KB.
        r1 = _make_run_dir(butler_nv, "ep-1-oldest", completed_at=now - 5 * DAY, video_bytes=4000, inter_bytes=4000)
        r2 = _make_run_dir(butler_nv, "ep-2-middle", completed_at=now - 3 * DAY, video_bytes=4000, inter_bytes=4000)
        r3 = _make_run_dir(butler_nv, "ep-3-newest", completed_at=now - 1 * DAY, video_bytes=4000, inter_bytes=4000)

        # Bamberg also has ~30 KB of young runs; size cap MUST NOT touch Bamberg!
        bam1 = _make_run_dir(bamberg_nv, "bam-1-oldest", completed_at=now - 5 * DAY, video_bytes=10000, inter_bytes=10000)
        bam2 = _make_run_dir(bamberg_nv, "bam-2-newest", completed_at=now - 1 * DAY, video_bytes=10000, inter_bytes=10000)

        self.cfg["butler_runs_cap_bytes"] = 12000
        self.cfg = activate_rules(self.cfg, categories=["butler_runs", "bamberg_runs"])
        self.scenario_enabled = True
        janitor = self.make_janitor()

        res = janitor.run(trigger="scheduled", categories=["butler_runs", "bamberg_runs"])
        # Oldest Butler runs removed until <= 12000 bytes; newest Butler run kept
        self.assertFalse(r1.exists())
        self.assertFalse(r2.exists())
        self.assertTrue(r3.exists())
        self.assertLessEqual(res["butler_runs_remaining_bytes"], 12000)
        self.assertIsNone(res["butler_runs_cap_missed_reason"])

        # Reporting records saved BEFORE size-cap deletions
        saved_ids = {r["stable_id"] for r in self.store.query("SELECT stable_id FROM reporting_records")}
        self.assertIn("butler_run:ep-1-oldest", saved_ids)
        self.assertIn("butler_run:ep-2-middle", saved_ids)

        # Bamberg untouched despite exceeding 12 KB!
        self.assertTrue(bam1.exists())
        self.assertTrue(bam2.exists())

    def test_size_cap_missed_reports_remaining_bytes_and_reason(self):
        butler_nv = Path(self.cfg["rules"]["butler_runs"]["directory"]) / "news-video"
        now = self.clock()

        # Published run with 10 KB preserved video + 4 KB intermediates
        pub = _make_run_dir(butler_nv, "ep-pub", completed_at=now - 2 * DAY, published="youtube", video_bytes=10000, inter_bytes=4000)
        # Owner-marked unpublished run with 8 KB
        marked = _make_run_dir(butler_nv, "ep-keep", completed_at=now - 3 * DAY, video_bytes=4000, inter_bytes=4000)
        _touch(marked / ".keep", "")

        self.cfg["butler_runs_cap_bytes"] = 5000
        self.cfg = activate_rules(self.cfg, categories=["butler_runs"])
        self.scenario_enabled = True
        janitor = self.make_janitor()

        res = janitor.run(trigger="scheduled", categories=["butler_runs"])
        # Published run had intermediates pruned, video preserved; owner-marked untouched
        self.assertTrue((pub / "render" / "episode.mp4").is_file())
        self.assertFalse((pub / "assets").exists())
        self.assertTrue(marked.exists())
        self.assertGreater(res["butler_runs_remaining_bytes"], 5000)
        self.assertIsNotNone(res["butler_runs_cap_missed_reason"])
        self.assertIn("protected published videos", res["butler_runs_cap_missed_reason"])
        self.assertIn("owner-marked", res["butler_runs_cap_missed_reason"])
        self.assertIn("cap MISSED", res["report"])

        # Persisted in retention_runs table
        hist = janitor.history(limit=1)
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["butler_runs_remaining_bytes"], res["butler_runs_remaining_bytes"])
        self.assertEqual(hist[0]["butler_runs_cap_missed_reason"], res["butler_runs_cap_missed_reason"])


class ReportingRecordPrerequisiteTests(RetentionTestCase):
    def test_codex_token_extraction_and_dispatch_record(self):
        self.assertIsNone(extract_codex_tokens_from_text("no usage here"))
        self.assertEqual(extract_codex_tokens_from_text("tokens used\n1,234\nlater\ntokens used\n55,127\n"), 55127)
        self.assertEqual(extract_codex_tokens_from_text("tokens used\n0\n"), 0)

        disp_root = Path(self.cfg["rules"]["dispatches"]["directory"])
        ts = self.clock() - 20 * DAY
        d_codex = _make_dispatch_dir(
            disp_root, "20261110-codex", finished_at=ts,
            backend="codex", model="gpt-6.1-sol",
            stderr_text="thinking...\ntokens used\n12,345\nfinal\ntokens used\n98,765\n",
        )
        rec = extract_dispatch_record(d_codex)
        self.assertEqual(rec["stable_id"], "dispatch:20261110-codex")
        self.assertEqual(rec["kind"], "dispatch")
        self.assertEqual(rec["outcome"], "succeeded")
        self.assertEqual(rec["meta"]["total_tokens"], 98765)
        self.assertEqual(rec["meta"]["token_source"], "stderr.log")
        # Prompt secrets must not leak into saved record
        self.assertNotIn("sk-", dumps(rec))

        # Missing usage stays None; explicit observed 0 stays 0
        d_missing = _make_dispatch_dir(disp_root, "20261110-missing", finished_at=ts, stderr_text="no tokens line")
        self.assertIsNone(extract_dispatch_record(d_missing)["meta"]["total_tokens"])

        d_zero = _make_dispatch_dir(disp_root, "20261110-zero", finished_at=ts, result_extra={"total_tokens": 0})
        self.assertEqual(extract_dispatch_record(d_zero)["meta"]["total_tokens"], 0)

    def test_reporting_record_write_failure_defers_deletion_for_all_covered_categories(self):
        butler_nv = Path(self.cfg["rules"]["butler_runs"]["directory"]) / "news-video"
        bamberg_nv = Path(self.cfg["rules"]["bamberg_runs"]["directory"])
        disp_root = Path(self.cfg["rules"]["dispatches"]["directory"])
        old_ts = self.clock() - 20 * DAY
        young_ts = self.clock() - 2 * DAY

        b_age = _make_run_dir(butler_nv, "ep-age", completed_at=old_ts, video_bytes=4000, inter_bytes=4000)
        b_cap = _make_run_dir(butler_nv, "ep-cap", completed_at=young_ts, video_bytes=4000, inter_bytes=4000)
        bam_age = _make_run_dir(bamberg_nv, "bam-age", completed_at=old_ts, video_bytes=2000, inter_bytes=2000)
        disp_age = _make_dispatch_dir(disp_root, "disp-age", finished_at=old_ts, stderr_text="tokens used\n4,200\n")

        self.cfg["butler_runs_cap_bytes"] = 1000
        self.cfg = activate_rules(self.cfg, categories=["butler_runs", "bamberg_runs", "dispatches"])
        self.scenario_enabled = True

        def failing_saver(_record):
            raise StorageExhausted("simulated full disk")

        janitor_fail = self.make_janitor(record_saver=failing_saver)
        res_fail = janitor_fail.run(trigger="scheduled", categories=["butler_runs", "bamberg_runs", "dispatches"])

        # NOTHING deleted when durable write fails!
        self.assertTrue(b_age.exists())
        self.assertTrue(b_cap.exists())
        self.assertTrue(bam_age.exists())
        self.assertTrue(disp_age.exists())
        self.assertEqual(res_fail["removed_count"], 0)
        self.assertEqual(res_fail["failed_count"], 4)
        self.assertTrue(all(f["reason"] == "reporting_record_write_failed" for f in res_fail["failed"]))
        self.assertIn("reporting record write failure", res_fail["butler_runs_cap_missed_reason"])

        # Once durable writes succeed, all 4 folders are deleted and records exist in DB!
        janitor_ok = self.make_janitor()
        res_ok = janitor_ok.run(trigger="scheduled", categories=["butler_runs", "bamberg_runs", "dispatches"])
        self.assertFalse(b_age.exists())
        self.assertFalse(b_cap.exists())
        self.assertFalse(bam_age.exists())
        self.assertFalse(disp_age.exists())
        self.assertEqual(res_ok["removed_count"], 4)
        self.assertEqual(res_ok["failed_count"], 0)

        rows = {r["stable_id"]: dict(r) for r in self.store.query("SELECT * FROM reporting_records")}
        self.assertEqual(
            set(rows.keys()),
            {"butler_run:ep-age", "butler_run:ep-cap", "bamberg_run:bam-age", "dispatch:disp-age"},
        )
        self.assertEqual(json.loads(rows["dispatch:disp-age"]["meta"])["total_tokens"], 4200)


class AllRemainingCategoriesTests(RetentionTestCase):
    def test_dispatches_active_and_uncertain_protection(self):
        disp_root = Path(self.cfg["rules"]["dispatches"]["directory"])
        old_ts = self.clock() - 20 * DAY
        young_ts = self.clock() - 2 * DAY

        d_done = _make_dispatch_dir(disp_root, "disp-done-old", finished_at=old_ts, status="done")
        d_failed = _make_dispatch_dir(disp_root, "disp-failed-old", finished_at=old_ts, status="failed", exit_code=1)
        d_young = _make_dispatch_dir(disp_root, "disp-young", finished_at=young_ts, status="done")
        d_running = _make_dispatch_dir(disp_root, "disp-running", finished_at=old_ts, status="running")
        d_live_pid = _make_dispatch_dir(disp_root, "disp-live-pid", finished_at=old_ts, status="done", monitor_pid=os.getpid())
        d_nometa = _make_dispatch_dir(disp_root, "disp-nometa", finished_at=old_ts, omit_meta=True)
        d_active_op = _make_dispatch_dir(disp_root, "disp-op-ref", finished_at=old_ts, status="done")
        self._insert_operation("op-1", "running", params={"dispatch_id": "disp-op-ref"})

        self.cfg = activate_rules(self.cfg, categories=["dispatches"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["dispatches"])

        self.assertFalse(d_done.exists())
        self.assertFalse(d_failed.exists())
        self.assertTrue(d_young.exists())
        self.assertTrue(d_running.exists())
        self.assertTrue(d_live_pid.exists())
        self.assertTrue(d_nometa.exists())
        self.assertTrue(d_active_op.exists())
        self.assertEqual(res["removed_count"], 2)

        rows = {r["stable_id"]: r["outcome"] for r in self.store.query("SELECT stable_id, outcome FROM reporting_records")}
        self.assertEqual(rows["dispatch:disp-done-old"], "succeeded")
        self.assertEqual(rows["dispatch:disp-failed-old"], "failed")

    def test_media_cleanup_and_published_video_preservation(self):
        butler_nv = Path(self.cfg["rules"]["butler_runs"]["directory"]) / "news-video"
        media_root = Path(self.cfg["rules"]["media"]["directory"])
        old_ts = self.clock() - 40 * DAY
        young_ts = self.clock() - 5 * DAY

        # Known published run so media matches episode_id & sha256
        pub_run = _make_run_dir(butler_nv, "daily-2026-10-01-evening", completed_at=old_ts, published="youtube", video_bytes=512)
        pub_video_bytes = (pub_run / "render" / "episode.mp4").read_bytes()

        old_inbound = _touch(media_root / "inbound" / "old.jpg", b"jpg", mtime=old_ts)
        young_inbound = _touch(media_root / "inbound" / "young.jpg", b"jpg", mtime=young_ts)
        old_browser = _touch(media_root / "browser" / "shot.png", b"png", mtime=old_ts)
        old_unpub_vid = _touch(media_root / "old_unpub.mp4", b"UNPUB" * 50, mtime=old_ts)

        # Protected published videos in media
        sidecar_vid = _touch(media_root / "special.mp4", b"SPECIAL", mtime=old_ts)
        sidecar_json = _touch(media_root / "special.mp4.youtube.json", json.dumps({"status": "published"}), mtime=old_ts)
        butler_news_vid = _touch(media_root / "butler-news" / "ep-old" / "episode.mp4", b"BN", mtime=old_ts)
        stem_match_vid = _touch(media_root / "daily-2026-10-01-evening.mp4", b"COPY", mtime=old_ts)
        sha_match_vid = _touch(media_root / "renamed_copy.mp4", pub_video_bytes, mtime=old_ts)

        # media/news-video pending vs old dryrun
        pending_nv = _make_run_dir(media_root / "news-video", "ep-pending", completed_at=old_ts, published="pending")
        old_dryrun_nv = media_root / "news-video" / "dryrun-old"
        _touch(old_dryrun_nv / "tmp.txt", "dryrun", mtime=old_ts)
        _set_mtime(old_dryrun_nv, old_ts)

        self.cfg = activate_rules(self.cfg, categories=["media"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["media"])

        self.assertFalse(old_inbound.exists())
        self.assertFalse(old_browser.exists())
        self.assertFalse(old_unpub_vid.exists())
        self.assertFalse(old_dryrun_nv.exists())
        self.assertTrue(young_inbound.exists())
        self.assertTrue(sidecar_vid.exists())
        self.assertTrue(sidecar_json.exists())
        self.assertTrue(butler_news_vid.exists())
        self.assertTrue(stem_match_vid.exists())
        self.assertTrue(sha_match_vid.exists())
        self.assertTrue(pending_nv.exists())
        self.assertEqual(res["removed_count"], 4)

    def test_release_backups_keep_latest_5(self):
        rb_root = Path(self.cfg["rules"]["release_backups"]["directory"])
        now = self.clock()
        dirs = []
        # Create 8 release backups all older than 14 days
        for i in range(8):
            d = rb_root / f"2026100{i}T000000Z"
            ts = now - (30 - i) * DAY  # i=0 oldest (30d), i=7 newest (23d)
            _touch(d / "bundle.tar", b"B" * 100, mtime=ts)
            _set_mtime(d, ts)
            dirs.append(d)

        self.cfg = activate_rules(self.cfg, categories=["release_backups"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["release_backups"])

        # Oldest 3 removed, newest 5 kept despite being > 14 days old
        for d in dirs[:3]:
            self.assertFalse(d.exists(), d.name)
        for d in dirs[3:]:
            self.assertTrue(d.exists(), d.name)
        self.assertEqual(res["removed_count"], 3)
        self.assertEqual(sum(1 for s in res["skipped"] if s["reason"] == "keep_latest_protected"), 5)

    def test_config_backups_keep_latest_5_and_never_touch_active_or_last_good(self):
        oc_root = Path(self.cfg["rules"]["config_backups"]["directory"])
        now = self.clock()

        active_cfg = _touch(oc_root / "openclaw.json", '{"live":true}', mtime=now - 90 * DAY)
        last_good = _touch(oc_root / "openclaw.json.last-good", '{"good":true}', mtime=now - 90 * DAY)
        unrelated = _touch(oc_root / "other.json", '{"keep":true}', mtime=now - 90 * DAY)
        backup_dir = oc_root / "openclaw.json.bak-dir"
        _touch(backup_dir / "x", "x", mtime=now - 90 * DAY)
        _set_mtime(backup_dir, now - 90 * DAY)

        backups = []
        names = [
            "openclaw.json.bak.1",
            "openclaw.json.bak.2",
            "openclaw.json.pre-acp",
            "openclaw.json.before-upgrade",
            "openclaw.json.bak-2026-10-01",
            "openclaw.json.bak-2026-10-02",
            "openclaw.json.pre-2026-10-03",
        ]
        for idx, name in enumerate(names):
            ts = now - (50 - idx) * DAY  # idx=0 oldest, idx=6 newest (all > 30d)
            backups.append(_touch(oc_root / name, "{}", mtime=ts))

        self.cfg = activate_rules(self.cfg, categories=["config_backups"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["config_backups"])

        self.assertTrue(active_cfg.exists())
        self.assertTrue(last_good.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(backup_dir.exists())
        for p in backups[:2]:
            self.assertFalse(p.exists(), p.name)
        for p in backups[2:]:
            self.assertTrue(p.exists(), p.name)
        self.assertEqual(res["removed_count"], 2)

    def test_butler_sessions_requires_confirmed_inactive(self):
        sess_root = Path(self.cfg["rules"]["butler_sessions"]["directory"])
        old_ts = self.clock() - 45 * DAY
        young_ts = self.clock() - 5 * DAY

        plain_active = _touch(sess_root / "sess-active.jsonl", "{}", mtime=old_ts)
        plain_open_win = _touch(sess_root / "sess-open-win.jsonl", "{}", mtime=old_ts)
        plain_done = _touch(sess_root / "sess-done.jsonl", "{}", mtime=old_ts)
        plain_archived = _touch(sess_root / "sess-arch.jsonl", "{}", mtime=old_ts)
        plain_young = _touch(sess_root / "sess-done-young.jsonl", "{}", mtime=young_ts)
        migrated_old = _touch(sess_root / "sess-mig.jsonl.migrated", "{}", mtime=old_ts)
        deleted_old = _touch(sess_root / "sess-del.jsonl.deleted.2026-10-01", "{}", mtime=old_ts)
        codex_mig = _touch(sess_root / "sess-cx.jsonl.codex-app-server.json.migrated", "{}", mtime=old_ts)
        traj_old = _touch(sess_root / "sess-tr.trajectory-path.json", "{}", mtime=old_ts)
        cold_old = _touch(sess_root / "cold" / "sess-cold.jsonl", "{}", mtime=old_ts)
        archive_dir = sess_root / "_archive-unknown"
        _touch(archive_dir / "a.jsonl", "{}", mtime=old_ts)

        # Case 1: NO openclaw-agent.sqlite and NO sessions.json -> plain *.jsonl skipped as uncertain!
        self.cfg = activate_rules(self.cfg, categories=["butler_sessions"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        dry = janitor.dry_run(categories=["butler_sessions"])
        dry_paths = {c["path"] for c in dry["candidates"]}
        self.assertNotIn(str(plain_done), dry_paths)
        self.assertNotIn(str(plain_archived), dry_paths)
        self.assertTrue(any(s["path"] == str(plain_done) and s["reason"] == "uncertain_session_state" for s in dry["skipped"]))
        # Explicitly migrated/deleted/cold are eligible even without DB
        self.assertIn(str(migrated_old), dry_paths)
        self.assertIn(str(deleted_old), dry_paths)
        self.assertIn(str(codex_mig), dry_paths)
        self.assertIn(str(cold_old), dry_paths)

        # Case 2: With openclaw-agent.sqlite confirming active vs inactive sessions
        self._create_agent_db(
            nodes=[
                ("k1", "sess-active", "running", None),
                ("k2", "sess-done", "done", None),
                ("k3", "sess-arch", None, int(old_ts)),
            ],
            windows=[
                ("sess-open-win", "k4", None, None),
                ("sess-done", "k2", "done", int(old_ts)),
            ],
        )
        res = janitor.run(trigger="scheduled", categories=["butler_sessions"])
        self.assertTrue(plain_active.exists())
        self.assertTrue(plain_open_win.exists())
        self.assertTrue(plain_young.exists())
        self.assertTrue(archive_dir.exists())
        self.assertFalse(plain_done.exists())
        self.assertFalse(plain_archived.exists())
        self.assertFalse(migrated_old.exists())
        self.assertFalse(deleted_old.exists())
        self.assertFalse(codex_mig.exists())
        self.assertFalse(traj_old.exists())
        self.assertFalse(cold_old.exists())
        self.assertEqual(res["removed_count"], 7)

    def test_cli_images_cleanup(self):
        cli_root = Path(self.cfg["rules"]["cli_images"]["directory"])
        old_ts = self.clock() - 20 * DAY
        young_ts = self.clock() - 2 * DAY

        old_img = _touch(cli_root / "old.png", b"PNG", mtime=old_ts)
        young_img = _touch(cli_root / "young.png", b"PNG", mtime=young_ts)
        keep_img = _touch(cli_root / "keep.png", b"PNG", mtime=old_ts)
        _touch(cli_root / "keep.png.keep", "")
        op_img = _touch(cli_root / "in-use.jpg", b"JPG", mtime=old_ts)
        self._insert_operation("op-img", "awaiting_approval", params={"image_path": str(op_img)})

        self.cfg = activate_rules(self.cfg, categories=["cli_images"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["cli_images"])

        self.assertFalse(old_img.exists())
        self.assertTrue(young_img.exists())
        self.assertTrue(keep_img.exists())
        self.assertTrue(op_img.exists())
        self.assertEqual(res["removed_count"], 1)

    def test_delivery_dead_letters_measured_from_closure_and_skips_uncertain(self):
        dl_root = Path(self.cfg["rules"]["delivery_dead_letters"]["directory"])
        now = self.clock()
        very_old_mtime = now - 100 * DAY
        fresh_mtime = now - 1 * DAY

        # 1. Open (no closure, no delivery row) with very old mtime -> MUST SKIP
        f_open = _touch(dl_root / "dl-open.json", json.dumps({"id": "dl-open"}), mtime=very_old_mtime)
        # 2. Uncertain delivery state -> MUST SKIP
        f_uncertain = _touch(dl_root / "dl-uncertain.json", json.dumps({"id": "dl-uncertain"}), mtime=very_old_mtime)
        self._insert_delivery("d-unc", "gateway:dl-uncertain", "uncertain", updated_at=now - 30 * DAY)
        # 3. Failed delivery but linked operation still needs_reconciliation -> MUST SKIP
        f_unresolved_op = _touch(dl_root / "dl-op.json", json.dumps({"id": "dl-op"}), mtime=very_old_mtime)
        self._insert_operation("op-recon", "needs_reconciliation")
        self._insert_delivery("d-op", "gateway:dl-op", "failed", updated_at=now - 30 * DAY, operation="op-recon")
        # 4. Very old mtime, closed ONLY 5 days ago -> MUST KEEP (retention measured from closed_at!)
        f_recent_close = _touch(dl_root / "dl-recent-close.json", json.dumps({"id": "dl-recent-close"}), mtime=very_old_mtime)
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO dead_letter_closures VALUES(?,?,?,?,?)",
                ("dl-recent-close", "owner_closed", now - 5 * DAY, "owner", "checked"),
            )
        # 5. Fresh mtime (1 day), closed 20 days ago via explicit owner closure -> MUST DELETE
        f_owner_closed = _touch(dl_root / "dl-owner-closed.json.migrated", json.dumps({"id": "dl-owner-closed"}), mtime=fresh_mtime)
        with self.store.transaction(guard=False) as db:
            db.execute(
                "INSERT INTO dead_letter_closures VALUES(?,?,?,?,?)",
                ("dl-owner-closed", "owner_closed", now - 20 * DAY, "owner", "resolved"),
            )
        # 6. Confirmed final delivery disposition (delivered) 20 days ago -> MUST DELETE
        f_delivered = _touch(dl_root / "dl-delivered.json", json.dumps({"id": "dl-delivered"}), mtime=fresh_mtime)
        self._insert_delivery("d-deliv", "gateway:dl-delivered", "delivered", updated_at=now - 20 * DAY)

        self.cfg = activate_rules(self.cfg, categories=["delivery_dead_letters"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["delivery_dead_letters"])

        self.assertTrue(f_open.exists())
        self.assertTrue(f_uncertain.exists())
        self.assertTrue(f_unresolved_op.exists())
        self.assertTrue(f_recent_close.exists())
        self.assertFalse(f_owner_closed.exists())
        self.assertFalse(f_delivered.exists())
        self.assertEqual(res["removed_count"], 2)

        # Test close_dead_letter helper API directly
        closed = janitor.close_dead_letter("dl-uncertain", actor="owner", reason="manually verified")
        self.assertEqual(closed["disposition"], "owner_closed")
        # Not yet 14 days from closure -> still kept
        res2 = janitor.run(trigger="scheduled", categories=["delivery_dead_letters"])
        self.assertTrue(f_uncertain.exists())
        self.assertEqual(res2["removed_count"], 0)
        # Advance clock 15 days -> BOTH dl-uncertain (15d since closure) and dl-recent-close (20d since closure) are deleted;
        # open and unresolved-operation dead letters remain protected!
        self.clock.advance(15 * DAY)
        res3 = janitor.run(trigger="scheduled", categories=["delivery_dead_letters"])
        self.assertFalse(f_uncertain.exists())
        self.assertFalse(f_recent_close.exists())
        self.assertTrue(f_open.exists())
        self.assertTrue(f_unresolved_op.exists())
        self.assertEqual(res3["removed_count"], 2)


class ContainmentProtectionAndDryRunTests(RetentionTestCase):
    def test_symlinks_outside_root_are_never_followed_or_deleted(self):
        outside = self.tmp / "outside_secret"
        outside_file = _touch(outside / "precious.txt", "do not delete", mtime=self.clock() - 60 * DAY)

        tmp_root = Path(self.cfg["rules"]["tmp"]["directory"])
        tmp_root.mkdir(parents=True, exist_ok=True)
        link_dir = tmp_root / "escape-dir"
        link_dir.symlink_to(outside)
        link_file = tmp_root / "escape-file"
        link_file.symlink_to(outside_file)

        # Also test symlink inside an eligible release backup pointing outside
        rb_root = Path(self.cfg["rules"]["release_backups"]["directory"])
        old_ts = self.clock() - 30 * DAY
        for i in range(6):
            d = rb_root / f"rel-{i}"
            _touch(d / "app.py", "print(1)", mtime=old_ts - (6 - i) * DAY)
            if i == 0:
                (d / "ext_link").symlink_to(outside_file)
            _set_mtime(d, old_ts - (6 - i) * DAY)

        self.cfg = activate_rules(self.cfg, categories=["tmp", "release_backups"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["tmp", "release_backups"])

        # Outside target completely untouched!
        self.assertTrue(outside_file.is_file())
        self.assertEqual(outside_file.read_text(), "do not delete")
        # Top-level symlinks in tmp were skipped, NOT deleted
        self.assertTrue(link_dir.is_symlink())
        self.assertTrue(link_file.is_symlink())
        self.assertTrue(any(s["path"] == str(link_dir) and s["reason"] == "symlink_outside_root" for s in res["skipped"]))
        self.assertTrue(any(s["path"] == str(link_file) and s["reason"] == "symlink_outside_root" for s in res["skipped"]))
        # Oldest release backup removed without harming external symlink target
        self.assertFalse((rb_root / "rel-0").exists())

    def test_owner_marks_keep_files_xattr_and_db_pins(self):
        tmp_root = Path(self.cfg["rules"]["tmp"]["directory"])
        old_ts = self.clock() - 30 * DAY

        d_keep = tmp_root / "dir-keep"
        _touch(d_keep / "data.bin", b"123", mtime=old_ts)
        _touch(d_keep / ".keep", "")
        _set_mtime(d_keep, old_ts)

        f_sib_keep = _touch(tmp_root / "file-keep.txt", "keep me", mtime=old_ts)
        _touch(tmp_root / "file-keep.txt.butler-keep", "")

        f_pinned = _touch(tmp_root / "file-pinned.txt", "pin me", mtime=old_ts)
        f_xattr = _touch(tmp_root / "file-tagged.txt", "finder tagged", mtime=old_ts)
        f_plain = _touch(tmp_root / "file-plain.txt", "delete me", mtime=old_ts)

        self.cfg = activate_rules(self.cfg, categories=["tmp"])
        self.scenario_enabled = True
        janitor = self.make_janitor()

        pin_rec = janitor.pin(f_pinned, actor="owner", reason="important")
        self.assertEqual(len(janitor.list_pins()), 1)
        self.assertEqual(pin_rec["actor"], "owner")

        tag_plist = plistlib.dumps(["Butler-Keep\n6"], fmt=plistlib.FMT_BINARY)

        def fake_read_xattr(path: Path, name: str):
            if path.resolve() == f_xattr.resolve():
                return tag_plist
            return None

        with mock.patch("butler_core.retention._read_xattr", side_effect=fake_read_xattr):
            res = janitor.run(trigger="scheduled", categories=["tmp"])

        self.assertTrue(d_keep.exists())
        self.assertTrue(f_sib_keep.exists())
        self.assertTrue(f_pinned.exists())
        self.assertTrue(f_xattr.exists())
        self.assertFalse(f_plain.exists())
        self.assertEqual(res["removed_count"], 1)

        # Unpinning allows deletion on next run
        unpin_res = janitor.unpin(f_pinned)
        self.assertTrue(unpin_res["removed"])
        self.assertEqual(janitor.list_pins(), [])
        with mock.patch("butler_core.retention._read_xattr", side_effect=fake_read_xattr):
            res2 = janitor.run(trigger="scheduled", categories=["tmp"])
        self.assertFalse(f_pinned.exists())
        self.assertEqual(res2["removed_count"], 1)

    def test_active_lock_live_pid_and_active_operation_skip(self):
        butler_nv = Path(self.cfg["rules"]["butler_runs"]["directory"]) / "news-video"
        old_ts = self.clock() - 30 * DAY

        r_locked = _make_run_dir(butler_nv, "ep-locked", completed_at=old_ts)
        lock_file = _touch(butler_nv / ".ep-locked.lock", "")
        r_pid = _make_run_dir(butler_nv, "ep-live-pid", completed_at=old_ts)
        _touch(butler_nv / "ep-live-pid.render.pid", f"{os.getpid()}\n")
        r_op = _make_run_dir(butler_nv, "ep-active-op", completed_at=old_ts)
        self._insert_operation("op-run", "needs_reconciliation", params={"episode_id": "ep-active-op"})
        r_inprog = _make_run_dir(butler_nv, "ep-rendering", completed_at=old_ts, status="rendering")

        self.cfg = activate_rules(self.cfg, categories=["butler_runs"])
        self.scenario_enabled = True
        janitor = self.make_janitor()

        lock_fd = os.open(lock_file, os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = janitor.run(trigger="scheduled", categories=["butler_runs"])
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

        self.assertTrue(r_locked.exists())
        self.assertTrue(r_pid.exists())
        self.assertTrue(r_op.exists())
        self.assertTrue(r_inprog.exists())
        self.assertEqual(res["removed_count"], 0)
        reasons = {s["path"]: s["reason"] for s in res["skipped"]}
        self.assertEqual(reasons[str(r_locked)], "active_lock")
        self.assertEqual(reasons[str(r_pid)], "active_pid")
        self.assertEqual(reasons[str(r_op)], "active_operation")
        self.assertEqual(reasons[str(r_inprog)], "run_in_progress")

    def test_on_demand_dry_run_deletes_nothing_and_lists_rules(self):
        tmp_root = Path(self.cfg["rules"]["tmp"]["directory"])
        old_file = _touch(tmp_root / "old.dat", b"1234567890", mtime=self.clock() - 25 * DAY)
        # Even while scenario & rules are inactive, dry_run previews candidates!
        self.scenario_enabled = False
        janitor = self.make_janitor()

        dry = janitor.dry_run(categories=["tmp"])
        self.assertTrue(dry["dry_run"])
        self.assertTrue(old_file.exists())
        self.assertEqual(len(dry["candidates"]), 1)
        self.assertEqual(dry["candidates"][0]["path"], str(old_file))
        self.assertEqual(dry["candidates"][0]["rule"], "tmp:age>14d")
        self.assertFalse(dry["candidates"][0]["active_rule"])
        self.assertEqual(dry["total_candidate_bytes"], 10)
        self.assertIn("tmp", dry["inactive_categories"])

        # force_dry_run via run() also deletes nothing and records history
        res = janitor.run(trigger="manual", categories=["tmp"], force_dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertTrue(old_file.exists())
        self.assertEqual(len(janitor.history()), 1)
        self.assertTrue(janitor.history()[0]["dry_run"])

    def test_report_masks_secrets_and_schedule_runs_once_per_local_day(self):
        # Verify report masks secret patterns
        fake_result = {
            "dry_run": False,
            "trigger": "scheduled",
            "removed": [{"path": "/tmp/sk-abcdef0123456789012345", "category": "tmp", "action": "delete_file", "bytes": 4096, "rule": "tmp:age>14d"}],
            "removed_bytes": 4096,
            "skipped": [{"path": "/tmp/x", "category": "tmp", "reason": "owner_marked"}],
            "failed": [{"path": "/tmp/y", "category": "dispatches", "reason": "reporting_record_write_failed", "error": "token ghp_123456789012345678901234"}],
            "butler_runs_remaining_bytes": 3 * 1024 * 1024 * 1024,
            "butler_runs_cap_bytes": 2 * 1024 * 1024 * 1024,
            "butler_runs_cap_missed_reason": "protected published videos (3)",
        }
        report = format_report(fake_result, diagnostics=self.diagnostics)
        self.assertNotIn("sk-abcdef0123456789012345", report)
        self.assertNotIn("ghp_123456789012345678901234", report)
        self.assertIn("[secret]", report)
        self.assertIn("cap MISSED", report)
        self.assertIn("protected published videos", report)

        # Schedule test in America/Chicago (default 03:30)
        zone = ZoneInfo("America/Chicago")
        before_slot = dt.datetime(2026, 12, 9, 3, 15, tzinfo=zone).timestamp()
        at_slot = dt.datetime(2026, 12, 9, 3, 35, tzinfo=zone).timestamp()
        next_day = dt.datetime(2026, 12, 10, 3, 35, tzinfo=zone).timestamp()

        self.clock.now = before_slot
        self.cfg = activate_rules(self.cfg, categories=["tmp"])
        self.scenario_enabled = True
        janitor = self.make_janitor()

        self.assertIsNone(janitor.maybe_run())

        self.clock.now = at_slot
        first = janitor.maybe_run()
        self.assertIsNotNone(first)
        self.assertTrue(first["executed"])
        self.assertEqual(self.store.meta("retention_last_day"), "2026-12-09")

        # Calling again same local day does nothing
        self.assertIsNone(janitor.maybe_run())

        # Next local day runs again
        self.clock.now = next_day
        second = janitor.maybe_run()
        self.assertIsNotNone(second)
        self.assertEqual(self.store.meta("retention_last_day"), "2026-12-10")

        # Status reflects everything cleanly
        st = janitor.status()
        self.assertTrue(st["scenario_enabled"])
        self.assertTrue(st["categories"]["tmp"]["active"])
        self.assertFalse(st["categories"]["media"]["active"])
        self.assertEqual(st["last_day"], "2026-12-10")
        self.assertIsNotNone(st["last_run"])

    def test_flat_butler_runs_sessions_json_and_dry_run_cap_preview(self):
        butler_root = Path(self.cfg["rules"]["butler_runs"]["directory"])
        sess_root = Path(self.cfg["rules"]["butler_sessions"]["directory"])
        oc_root = Path(self.cfg["rules"]["config_backups"]["directory"])
        now = self.clock()

        # Flat Butler run dir directly under butler_runs (no news-video/ subdir)
        flat_old = _make_run_dir(butler_root, "flat-ep-1", completed_at=now - 20 * DAY, video_bytes=3000, inter_bytes=3000)
        flat_young_a = _make_run_dir(butler_root, "flat-ep-2", completed_at=now - 5 * DAY, video_bytes=3000, inter_bytes=3000)
        flat_young_b = _make_run_dir(butler_root, "flat-ep-3", completed_at=now - 1 * DAY, video_bytes=3000, inter_bytes=3000)

        # sessions.json fallback (no openclaw-agent.sqlite)
        _touch(sess_root / "sessions.json", json.dumps({"main": {"sessionId": "s-live"}}), mtime=now)
        s_live = _touch(sess_root / "s-live.jsonl", "{}", mtime=now - 45 * DAY)
        s_dead = _touch(sess_root / "s-dead.jsonl", "{}", mtime=now - 45 * DAY)

        # Config backup symlink pointing outside ~/.openclaw must be skipped
        outside = _touch(self.tmp / "outside.json", "{}", mtime=now - 60 * DAY)
        oc_root.mkdir(parents=True, exist_ok=True)
        bad_cfg_link = oc_root / "openclaw.json.bak-evil"
        bad_cfg_link.symlink_to(outside)

        # Symlink pointing inside root skipped as symlink_skipped
        tmp_root = Path(self.cfg["rules"]["tmp"]["directory"])
        real_in = _touch(tmp_root / "real.txt", "hi", mtime=now - 20 * DAY)
        in_link = tmp_root / "in-link.txt"
        in_link.symlink_to(real_in)

        self.cfg["butler_runs_cap_bytes"] = 8000
        janitor = self.make_janitor()

        # Dry-run cap preview while inactive (include_inactive=True vs False)
        dry_inc = janitor.dry_run(categories=["butler_runs"], include_inactive=True)
        self.assertGreater(dry_inc["butler_runs_current_bytes"], 8000)
        self.assertLessEqual(dry_inc["butler_runs_projected_bytes"], 8000)
        self.assertIsNone(dry_inc["butler_runs_cap_missed_reason"])
        cand_paths = [c["path"] for c in dry_inc["candidates"]]
        self.assertIn(str(flat_old), cand_paths)
        self.assertIn(str(flat_young_a), cand_paths)
        self.assertNotIn(str(flat_young_b), cand_paths)

        dry_exc = janitor.dry_run(categories=["butler_runs"], include_inactive=False)
        self.assertEqual(dry_exc["candidates"], [])

        # Activate and execute
        self.cfg = activate_rules(self.cfg, categories=["butler_runs", "butler_sessions", "config_backups", "tmp"])
        self.scenario_enabled = True
        res = janitor.run(trigger="scheduled", categories=["butler_runs", "butler_sessions", "config_backups", "tmp"])
        self.assertFalse(flat_old.exists())
        self.assertFalse(flat_young_a.exists())
        self.assertTrue(flat_young_b.exists())
        self.assertTrue(s_live.exists())
        self.assertFalse(s_dead.exists())
        self.assertTrue((sess_root / "sessions.json").exists())
        self.assertTrue(outside.exists())
        self.assertTrue(bad_cfg_link.is_symlink())
        self.assertTrue(any(s["path"] == str(bad_cfg_link) and s["reason"] == "symlink_outside_root" for s in res["skipped"]))
        self.assertTrue(in_link.is_symlink())
        self.assertTrue(any(s["path"] == str(in_link) and s["reason"] == "symlink_skipped" for s in res["skipped"]))

    def test_extract_run_record_and_save_reporting_record_idempotent(self):
        butler_nv = Path(self.cfg["rules"]["butler_runs"]["directory"]) / "news-video"
        run_dir = _make_run_dir(butler_nv, "ep-idemp", completed_at=self.clock() - 5 * DAY, published="youtube")
        rec = extract_run_record(run_dir, "butler_run")
        self.assertEqual(rec["stable_id"], "butler_run:ep-idemp")
        self.assertEqual(rec["outcome"], "published")
        save_reporting_record(self.store, rec)
        save_reporting_record(self.store, rec)
        count = self.store.one("SELECT COUNT(*) FROM reporting_records WHERE stable_id=?", ("butler_run:ep-idemp",))[0]
        self.assertEqual(count, 1)

    def test_real_darwin_xattr_finder_tag_protection(self):
        import subprocess
        import sys

        if sys.platform != "darwin":
            self.skipTest("macOS xattr test")
        tmp_root = Path(self.cfg["rules"]["tmp"]["directory"])
        tagged = _touch(tmp_root / "finder-keep.txt", "keep", mtime=self.clock() - 30 * DAY)
        plist_hex = plistlib.dumps(["keep\n6"], fmt=plistlib.FMT_BINARY).hex()
        proc = subprocess.run(
            ["xattr", "-wx", "com.apple.metadata:_kMDItemUserTags", plist_hex, str(tagged)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            self.skipTest(f"xattr not supported on temp fs: {proc.stderr}")
        _set_mtime(tagged, self.clock() - 30 * DAY)

        self.cfg = activate_rules(self.cfg, categories=["tmp"])
        self.scenario_enabled = True
        janitor = self.make_janitor()
        res = janitor.run(trigger="scheduled", categories=["tmp"])
        self.assertTrue(tagged.exists())
        self.assertEqual(res["removed_count"], 0)
        self.assertTrue(any(s["path"] == str(tagged) and s["reason"] == "owner_marked" for s in res["skipped"]))


if __name__ == "__main__":
    unittest.main()
