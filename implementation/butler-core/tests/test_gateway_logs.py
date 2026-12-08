"""REQ-002: gateway.log copy-truncate rotation and >=7-day detailed log retention."""
from __future__ import annotations

import datetime as dt
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from butler_core import gateway_logs
from butler_core.diagnostics import Diagnostics
from butler_core.gateway_logs import (
    GatewayLogManager,
    archive_detailed_logs,
    default_config,
    rotate_gateway_log,
)
from butler_core.store import Store, loads


def _utc_ts(year: int, month: int, day: int, hour: int = 12) -> float:
    return dt.datetime(year, month, day, hour, 0, tzinfo=dt.timezone.utc).timestamp()


class DefaultConfigTests(unittest.TestCase):
    def test_default_config_paths_and_limits(self):
        fake_home = Path("/Users/example")
        cfg = default_config(home=fake_home)
        self.assertEqual(cfg["gateway_log"], "/Users/example/Library/Logs/openclaw/gateway.log")
        self.assertEqual(cfg["max_bytes"], 16 * 1024 * 1024)
        self.assertEqual(cfg["keep_generations"], 5)
        self.assertEqual(cfg["detail_sources"], ["/tmp/openclaw", "/Users/example/.openclaw/logs"])
        self.assertEqual(cfg["archive_dir"], "/Users/example/.local/share/butler-core/gateway-logs")
        self.assertEqual(cfg["retain_days"], 14)
        self.assertEqual(cfg["check_interval_seconds"], 600)


class RotateGatewayLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log = self.root / "gateway.log"

    def test_missing_and_below_limit_do_not_rotate(self):
        self.assertEqual(rotate_gateway_log(self.log, max_bytes=100), {"rotated": False, "bytes": 0})
        self.log.write_bytes(b"a" * 100)
        self.assertEqual(rotate_gateway_log(self.log, max_bytes=100), {"rotated": False, "bytes": 100})
        self.assertFalse((self.root / "gateway.log.1").exists())

    def test_validation_rejects_bad_limits(self):
        self.log.write_bytes(b"x" * 20)
        with self.assertRaises(ValueError):
            rotate_gateway_log(self.log, max_bytes=0)
        with self.assertRaises(ValueError):
            rotate_gateway_log(self.log, max_bytes=-5)
        with self.assertRaises(ValueError):
            rotate_gateway_log(self.log, max_bytes=10, keep_generations=0)
        with self.assertRaises(ValueError):
            rotate_gateway_log(self.log, max_bytes=True)

    def test_refuses_symlink_gateway_log(self):
        outside = self.root / "secret.log"
        outside.write_bytes(b"sensitive" * 20)
        os.symlink(outside, self.log)
        with self.assertRaises(ValueError):
            rotate_gateway_log(self.log, max_bytes=10)
        self.assertEqual(outside.read_bytes(), b"sensitive" * 20)
        self.assertFalse((self.root / "gateway.log.1").exists())

    def test_open_append_handle_survives_multiple_rotations_with_zero_nul_bytes(self):
        # Create gateway.log world-readable (0o644) to prove rotated generations are still 0o600.
        self.log.write_bytes(b"")
        os.chmod(self.log, 0o644)

        # Pre-seed surplus generations beyond keep_generations=3 to confirm cleanup.
        for extra in (4, 5, 6):
            (self.root / f"gateway.log.{extra}").write_bytes(f"surplus-{extra}\n".encode())

        with open(self.log, "ab", buffering=0) as writer:
            expected_prefix = b""
            for round_idx in range(1, 6):
                payload = f"round-{round_idx}-line\n".encode() * 10
                writer.write(payload)
                result = rotate_gateway_log(self.log, max_bytes=50, keep_generations=3)
                self.assertTrue(result["rotated"])
                self.assertEqual(result["rotated_bytes"], len(expected_prefix) + len(payload))
                self.assertLessEqual(result["generations"], 3)
                # Gateway keeps writing to the exact same O_APPEND fd after truncation.
                post = f"post-{round_idx}\n".encode()
                writer.write(post)
                # Verify live file starts cleanly at byte 0 with zero NUL bytes.
                live = self.log.read_bytes()
                self.assertEqual(live, post)
                self.assertNotIn(b"\x00", live)
                expected_prefix = post

        # Verify final generations 1..3 exist, surplus 4..6 are gone, zero NUL bytes, all 0o600.
        gen_names = sorted(p.name for p in self.root.iterdir() if p.name.startswith("gateway.log."))
        self.assertEqual(gen_names, ["gateway.log.1", "gateway.log.2", "gateway.log.3"])
        for gen_name in gen_names:
            gen_path = self.root / gen_name
            self.assertEqual(stat.S_IMODE(gen_path.stat().st_mode), 0o600)
            self.assertNotIn(b"\x00", gen_path.read_bytes())
        self.assertIn(b"round-5-line\n", (self.root / "gateway.log.1").read_bytes())
        self.assertIn(b"post-4\n", (self.root / "gateway.log.1").read_bytes())
        self.assertIn(b"round-4-line\n", (self.root / "gateway.log.2").read_bytes())
        self.assertIn(b"round-3-line\n", (self.root / "gateway.log.3").read_bytes())
        self.assertEqual(self.log.read_bytes(), b"post-5\n")

    def test_sustained_concurrent_writes_across_rotations(self):
        self.log.write_bytes(b"")
        os.chmod(self.log, 0o644)
        stop = threading.Event()
        write_errors: list[Exception] = []
        written_count = [0]

        def writer_loop():
            try:
                with open(self.log, "ab", buffering=0) as handle:
                    seq = 0
                    while not stop.is_set() or seq < 50:
                        seq += 1
                        handle.write(f"line-{seq:06d}-{'x' * 40}\n".encode())
                        written_count[0] = seq
                        if seq >= 400:
                            break
                        time.sleep(0.0005)
            except Exception as exc:
                write_errors.append(exc)

        thread = threading.Thread(target=writer_loop)
        thread.start()
        rotations = 0
        try:
            deadline = time.monotonic() + 5.0
            while thread.is_alive() and time.monotonic() < deadline:
                res = rotate_gateway_log(self.log, max_bytes=512, keep_generations=3)
                if res["rotated"]:
                    rotations += 1
                    self.assertLessEqual(res["generations"], 3)
                time.sleep(0.002)
            stop.set()
            thread.join(timeout=5.0)
        finally:
            stop.set()
            thread.join(timeout=2.0)

        self.assertEqual(write_errors, [])
        self.assertGreaterEqual(written_count[0], 50)
        self.assertGreaterEqual(rotations, 2)

        gen_files = sorted(p for p in self.root.iterdir() if p.name.startswith("gateway.log."))
        self.assertLessEqual(len(gen_files), 3)
        self.assertFalse((self.root / "gateway.log.partial").exists())
        for path in [self.log, *gen_files]:
            data = path.read_bytes()
            self.assertNotIn(b"\x00", data)
        for gen in gen_files:
            self.assertEqual(stat.S_IMODE(gen.stat().st_mode), 0o600)

    def test_copy_failure_leaves_live_log_intact_without_partial(self):
        original = b"important gateway output\n" * 20
        self.log.write_bytes(original)
        existing_gen1 = self.root / "gateway.log.1"
        existing_gen1.write_bytes(b"previous generation\n")

        with patch.object(gateway_logs.shutil, "copyfileobj", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                rotate_gateway_log(self.log, max_bytes=10, keep_generations=3)

        self.assertEqual(self.log.read_bytes(), original)
        self.assertEqual(existing_gen1.read_bytes(), b"previous generation\n")
        self.assertFalse((self.root / "gateway.log.partial").exists())
        self.assertFalse((self.root / "gateway.log.2").exists())

    def test_base_exception_during_copy_leaves_live_log_intact(self):
        original = b"do not truncate on interrupt\n" * 10
        self.log.write_bytes(original)
        with patch.object(gateway_logs.shutil, "copyfileobj", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                rotate_gateway_log(self.log, max_bytes=10)
        self.assertEqual(self.log.read_bytes(), original)
        self.assertFalse((self.root / "gateway.log.partial").exists())

    def test_keep_one_generation_removes_surplus(self):
        for n in (1, 2, 3):
            (self.root / f"gateway.log.{n}").write_bytes(f"old-{n}\n".encode())
        self.log.write_bytes(b"newest\n" * 10)
        res = rotate_gateway_log(self.log, max_bytes=10, keep_generations=1)
        self.assertEqual(res, {"rotated": True, "rotated_bytes": 70, "generations": 1})
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir() if p.name.startswith("gateway.log.")),
            ["gateway.log.1"],
        )
        self.assertEqual((self.root / "gateway.log.1").read_bytes(), b"newest\n" * 10)
        self.assertEqual(self.log.stat().st_size, 0)


class ArchiveDetailedLogsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tmp_src = self.root / "tmp" / "openclaw"
        self.home_src = self.root / ".openclaw" / "logs"
        self.tmp_src.mkdir(parents=True)
        self.home_src.mkdir(parents=True)
        self.archive_dir = self.root / "archive"

    def test_retain_days_below_seven_rejected(self):
        for bad in (6, 1, 0, -3, True, "7"):
            with self.subTest(retain_days=bad), self.assertRaises(ValueError):
                archive_detailed_logs([self.tmp_src], self.archive_dir, retain_days=bad)

    def test_dual_sources_incremental_archive_and_permissions(self):
        # Pre-create archive_dir with overly permissive mode 0o755; archiver must tighten to 0o700.
        self.archive_dir.mkdir(mode=0o755)
        os.chmod(self.archive_dir, 0o755)

        day = "2026-12-08"
        tmp_log = self.tmp_src / f"openclaw-{day}.log"
        home_log = self.home_src / f"openclaw-{day}.log"
        tmp_log.write_text('{"src":"tmp","seq":1}\n')
        home_log.write_text('{"src":"openclaw","seq":1}\n')
        os.chmod(tmp_log, 0o644)
        os.chmod(home_log, 0o644)

        now = _utc_ts(2026, 12, 8)
        first = archive_detailed_logs([self.tmp_src, self.home_src], self.archive_dir, retain_days=14, now=now)
        self.assertEqual(first["errors"], [])
        self.assertEqual(
            sorted(first["archived"]),
            [f"openclaw-{day}.openclaw.log", f"openclaw-{day}.tmp.log"],
        )
        self.assertEqual(first["unchanged"], 0)
        self.assertEqual(first["pruned"], [])
        self.assertEqual(first["retained_count"], 2)
        self.assertEqual(first["coverage_days"], [day])

        # Verify directory is 0o700 and archived files are 0o600 even though sources were 0o644.
        self.assertEqual(stat.S_IMODE(self.archive_dir.stat().st_mode), 0o700)
        for name in first["archived"]:
            archived_file = self.archive_dir / name
            self.assertEqual(stat.S_IMODE(archived_file.stat().st_mode), 0o600)

        # Second run with no changes: nothing re-copied.
        second = archive_detailed_logs([self.tmp_src, self.home_src], self.archive_dir, retain_days=14, now=now)
        self.assertEqual(second["archived"], [])
        self.assertEqual(second["unchanged"], 2)
        self.assertEqual(second["retained_count"], 2)

        # Append to legacy tmp log: only tmp copy is updated incrementally.
        with open(tmp_log, "a") as handle:
            handle.write('{"src":"tmp","seq":2}\n')
        third = archive_detailed_logs([self.tmp_src, self.home_src], self.archive_dir, retain_days=14, now=now)
        self.assertEqual(third["archived"], [f"openclaw-{day}.tmp.log"])
        self.assertEqual(third["unchanged"], 1)
        self.assertIn('"seq":2', (self.archive_dir / f"openclaw-{day}.tmp.log").read_text())
        self.assertEqual(
            (self.archive_dir / f"openclaw-{day}.openclaw.log").read_text(),
            '{"src":"openclaw","seq":1}\n',
        )

    def test_archived_logs_survive_two_day_source_expiry_and_prune_past_retain_days(self):
        # Simulate 10 consecutive days where /tmp/openclaw deletes logs older than 2 days.
        start = dt.date(2026, 12, 1)
        retain_days = 7

        for offset in range(10):
            current = start + dt.timedelta(days=offset)
            # Write today's log into source
            src_file = self.tmp_src / f"openclaw-{current.isoformat()}.log"
            src_file.write_text(f"events for {current.isoformat()}\n")
            os.chmod(src_file, 0o644)

            # Simulate source's 2-day expiry: delete any source file older than 2 days
            for existing in list(self.tmp_src.iterdir()):
                file_date = dt.date.fromisoformat(existing.name.removeprefix("openclaw-").removesuffix(".log"))
                if (current - file_date).days >= 2:
                    existing.unlink()

            result = archive_detailed_logs([self.tmp_src, self.home_src], self.archive_dir, retain_days=retain_days, now=current)
            self.assertEqual(result["errors"], [])

            if offset == 7:
                # Day 8 (2026-12-08): source only has Dec 7 & Dec 8, but archive STILL retains Dec 1..Dec 8 (8 days >= 7)!
                self.assertEqual(len(list(self.tmp_src.iterdir())), 2)
                self.assertEqual(
                    result["coverage_days"],
                    [(start + dt.timedelta(days=d)).isoformat() for d in range(8)],
                )
                self.assertEqual(result["pruned"], [])
            elif offset == 8:
                # Day 9 (2026-12-09): Dec 1 is now 8 days old (> 7) and gets pruned; Dec 2..Dec 9 remain.
                self.assertEqual(result["pruned"], ["openclaw-2026-12-01.tmp.log"])
                self.assertEqual(
                    result["coverage_days"],
                    [(start + dt.timedelta(days=d)).isoformat() for d in range(1, 9)],
                )
            elif offset == 9:
                # Day 10 (2026-12-10): Dec 2 is pruned; Dec 3..Dec 10 (8 dates covering >=7 full days) remain.
                self.assertEqual(result["pruned"], ["openclaw-2026-12-02.tmp.log"])
                self.assertEqual(len(result["coverage_days"]), 8)
                self.assertEqual(result["coverage_days"][0], "2026-12-03")
                self.assertEqual(result["coverage_days"][-1], "2026-12-10")

        # Verify archived content from long-expired source files is intact and 0o600.
        dec3_archive = self.archive_dir / "openclaw-2026-12-03.tmp.log"
        self.assertFalse((self.tmp_src / "openclaw-2026-12-03.log").exists())
        self.assertEqual(dec3_archive.read_text(), "events for 2026-12-03\n")
        self.assertEqual(stat.S_IMODE(dec3_archive.stat().st_mode), 0o600)

    def test_same_day_truncation_preserves_larger_archive_without_data_loss(self):
        day = "2026-12-08"
        now = dt.date(2026, 12, 8)
        src = self.tmp_src / f"openclaw-{day}.log"
        large_content = "important incident line\n" * 50
        src.write_text(large_content)
        t1 = int(_utc_ts(2026, 12, 8, 10) * 1_000_000_000)
        os.utime(src, ns=(t1, t1))

        res1 = archive_detailed_logs([self.tmp_src], self.archive_dir, retain_days=7, now=now)
        self.assertEqual(res1["archived"], [f"openclaw-{day}.tmp.log"])

        # Case A: source truncated to 0 bytes -> existing archive must NOT be overwritten.
        src.write_text("")
        t2 = t1 + 10_000_000_000
        os.utime(src, ns=(t2, t2))
        res_empty = archive_detailed_logs([self.tmp_src], self.archive_dir, retain_days=7, now=now)
        self.assertEqual(res_empty["archived"], [])
        self.assertEqual((self.archive_dir / f"openclaw-{day}.tmp.log").read_text(), large_content)

        # Case B: source recreated with smaller newer content -> previous large copy preserved as .prev.log.
        small_new = "after restart\n"
        src.write_text(small_new)
        t3 = t2 + 10_000_000_000
        os.utime(src, ns=(t3, t3))
        res_shrink = archive_detailed_logs([self.tmp_src], self.archive_dir, retain_days=7, now=now)
        self.assertEqual(res_shrink["archived"], [f"openclaw-{day}.tmp.log"])
        self.assertEqual((self.archive_dir / f"openclaw-{day}.tmp.log").read_text(), small_new)
        prev_file = self.archive_dir / f"openclaw-{day}.tmp.prev.log"
        self.assertTrue(prev_file.is_file())
        self.assertEqual(prev_file.read_text(), large_content)
        self.assertEqual(stat.S_IMODE(prev_file.stat().st_mode), 0o600)
        self.assertEqual(res_shrink["retained_count"], 2)

        # Next unchanged run must not create duplicate .prev files.
        res_same = archive_detailed_logs([self.tmp_src], self.archive_dir, retain_days=7, now=now)
        self.assertEqual(res_same["archived"], [])
        self.assertEqual(res_same["unchanged"], 1)
        self.assertEqual(res_same["retained_count"], 2)

        # Both primary and .prev.log are pruned together once past retain_days.
        res_prune = archive_detailed_logs(
            [self.tmp_src],
            self.archive_dir,
            retain_days=7,
            now=dt.date(2026, 12, 16),
        )
        self.assertEqual(
            sorted(res_prune["pruned"]),
            [f"openclaw-{day}.tmp.log", f"openclaw-{day}.tmp.prev.log"],
        )
        self.assertEqual(res_prune["retained_count"], 0)

    def test_symlink_outside_source_directory_is_ignored(self):
        outside = self.root / "outside-secret.log"
        outside.write_text("top secret data\n")
        os.symlink(outside, self.tmp_src / "openclaw-2026-12-08.log")

        # Also symlink a whole directory as a source: must be ignored safely.
        outside_dir = self.root / "outside-dir"
        outside_dir.mkdir()
        (outside_dir / "openclaw-2026-12-08.log").write_text("outside dir secret\n")
        linked_source = self.root / "linked-source"
        os.symlink(outside_dir, linked_source)

        # Non-matching and invalid-date filenames are also ignored.
        (self.tmp_src / "openclaw-2026-99-99.log").write_text("bad date\n")
        (self.tmp_src / "unrelated.log").write_text("ignore me\n")

        res = archive_detailed_logs(
            [self.tmp_src, linked_source],
            self.archive_dir,
            retain_days=7,
            now=dt.date(2026, 12, 8),
        )
        self.assertEqual(res["archived"], [])
        self.assertEqual(res["retained_count"], 0)
        self.assertEqual(list(self.archive_dir.iterdir()), [])

    def test_symlink_archive_dir_is_rejected(self):
        real_dir = self.root / "real-archive"
        real_dir.mkdir()
        link_archive = self.root / "archive-link"
        os.symlink(real_dir, link_archive)
        with self.assertRaises(ValueError):
            archive_detailed_logs([self.tmp_src], link_archive, retain_days=7, now=dt.date(2026, 12, 8))

    def test_custom_colliding_source_basenames_do_not_collide(self):
        src_a = self.root / "x" / "gw" / "logs"
        src_b = self.root / "y" / "gw" / "logs"
        src_a.mkdir(parents=True)
        src_b.mkdir(parents=True)
        (src_a / "openclaw-2026-12-08.log").write_text("from-x\n")
        (src_b / "openclaw-2026-12-08.log").write_text("from-y\n")

        res = archive_detailed_logs([src_a, src_b], self.archive_dir, retain_days=7, now=dt.date(2026, 12, 8))
        self.assertEqual(len(res["archived"]), 2)
        self.assertEqual(len(set(res["archived"])), 2)
        contents = {(self.archive_dir / name).read_text() for name in res["archived"]}
        self.assertEqual(contents, {"from-x\n", "from-y\n"})

    def test_existing_loose_archived_file_mode_is_tightened_to_0o600(self):
        self.archive_dir.mkdir(mode=0o755)
        preexisting = self.archive_dir / "openclaw-2026-12-05.tmp.log"
        preexisting.write_text("prior archive\n")
        os.chmod(preexisting, 0o644)

        res = archive_detailed_logs([self.tmp_src], self.archive_dir, retain_days=7, now=dt.date(2026, 12, 8))
        self.assertEqual(res["retained_count"], 1)
        self.assertEqual(stat.S_IMODE(self.archive_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(preexisting.stat().st_mode), 0o600)

    def test_copy_error_cleans_up_temp_file_and_keeps_existing_archive(self):
        day = "2026-12-08"
        src = self.tmp_src / f"openclaw-{day}.log"
        src.write_text("first version\n")
        first = archive_detailed_logs([self.tmp_src], self.archive_dir, retain_days=7, now=dt.date(2026, 12, 8))
        self.assertEqual(first["archived"], [f"openclaw-{day}.tmp.log"])

        with open(src, "a") as handle:
            handle.write("second version\n")
        with patch.object(gateway_logs.shutil, "copyfileobj", side_effect=OSError("disk full")):
            failed = archive_detailed_logs([self.tmp_src], self.archive_dir, retain_days=7, now=dt.date(2026, 12, 8))

        self.assertEqual(failed["archived"], [])
        self.assertEqual(len(failed["errors"]), 1)
        self.assertEqual((self.archive_dir / f"openclaw-{day}.tmp.log").read_text(), "first version\n")
        self.assertEqual([p.name for p in self.archive_dir.iterdir()], [f"openclaw-{day}.tmp.log"])


class GatewayLogManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = _utc_ts(2026, 12, 8, 12)
        self.store = Store(self.root / "state", reserve=0, clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.diagnostics = Diagnostics(self.store, clock=lambda: self.now)

        self.gw_log = self.root / "logs" / "gateway.log"
        self.gw_log.parent.mkdir(parents=True)
        self.tmp_src = self.root / "tmp" / "openclaw"
        self.home_src = self.root / ".openclaw" / "logs"
        self.tmp_src.mkdir(parents=True)
        self.home_src.mkdir(parents=True)
        self.archive_dir = self.root / "state" / "gateway-logs"

        self.enabled = True
        self.cfg = {
            "gateway_log": str(self.gw_log),
            "max_bytes": 50,
            "keep_generations": 3,
            "detail_sources": [str(self.tmp_src), str(self.home_src)],
            "archive_dir": str(self.archive_dir),
            "retain_days": 10,
            "check_interval_seconds": 600,
        }
        self.manager = GatewayLogManager(
            self.store,
            self.diagnostics,
            lambda: (self.enabled, dict(self.cfg)),
            clock=lambda: self.now,
        )

    def _diag_kinds(self) -> list[str]:
        return [row["kind"] for row in self.store.query("SELECT kind FROM diagnostics ORDER BY id")]

    def test_maybe_run_respects_enabled_and_interval_and_records_diagnostics(self):
        self.gw_log.write_bytes(b"log entry\n" * 10)
        (self.tmp_src / "openclaw-2026-12-08.log").write_text("detail line\n")

        # Disabled -> no-op.
        self.enabled = False
        self.assertIsNone(self.manager.maybe_run())
        self.assertIsNone(self.store.meta("gateway_logs_last"))
        self.assertEqual(self._diag_kinds(), [])

        # Enabled -> runs immediately on first tick.
        self.enabled = True
        first = self.manager.maybe_run()
        self.assertIsNotNone(first)
        self.assertTrue(first["ok"])
        self.assertTrue(first["rotation"]["rotated"])
        self.assertEqual(first["archive"]["archived"], ["openclaw-2026-12-08.tmp.log"])
        self.assertEqual(self._diag_kinds(), ["gateway_logs.rotated", "gateway_logs.archived"])
        self.assertEqual(float(self.store.meta("gateway_logs_last")), self.now)
        self.assertTrue(loads(self.store.meta("gateway_logs_status"))["ok"])

        # Within check_interval_seconds -> throttled.
        self.now += 599
        self.assertIsNone(self.manager.maybe_run())

        # At check_interval_seconds -> runs again; idle tick does not spam diagnostics.
        self.now += 1
        second = self.manager.maybe_run()
        self.assertIsNotNone(second)
        self.assertFalse(second["rotation"]["rotated"])
        self.assertEqual(second["archive"]["archived"], [])
        self.assertEqual(second["archive"]["unchanged"], 1)
        self.assertEqual(self._diag_kinds(), ["gateway_logs.rotated", "gateway_logs.archived"])
        self.assertEqual(float(self.store.meta("gateway_logs_last")), self.now)

    def test_rotation_error_does_not_prevent_archiving(self):
        # Plant a symlink at gateway.log so rotation raises ValueError.
        target = self.root / "elsewhere.log"
        target.write_bytes(b"x" * 100)
        os.symlink(target, self.gw_log)
        (self.home_src / "openclaw-2026-12-08.log").write_text("openclaw detail\n")

        result = self.manager.run()
        self.assertFalse(result["ok"])
        self.assertFalse(result["rotation"]["rotated"])
        self.assertIn("error", result["rotation"])
        self.assertEqual(result["archive"]["archived"], ["openclaw-2026-12-08.openclaw.log"])
        self.assertEqual(self._diag_kinds(), ["gateway_logs.error", "gateway_logs.archived"])

    def test_archive_error_does_not_prevent_rotation(self):
        self.gw_log.write_bytes(b"line\n" * 20)
        self.cfg["retain_days"] = 3  # invalid (< 7)

        result = self.manager.run()
        self.assertFalse(result["ok"])
        self.assertTrue(result["rotation"]["rotated"])
        self.assertEqual(result["archive"]["archived"], [])
        self.assertTrue(result["archive"]["errors"])
        self.assertEqual(self._diag_kinds(), ["gateway_logs.rotated", "gateway_logs.error"])

    def test_status_reports_live_size_generations_mode_files_coverage_and_last_run(self):
        # Before any run
        initial = self.manager.status()
        self.assertTrue(initial["enabled"])
        self.assertFalse(initial["gateway_log"]["exists"])
        self.assertEqual(initial["gateway_log"]["generations"], 0)
        self.assertIsNone(initial["archive_dir_mode"])
        self.assertEqual(initial["retained_files"], [])
        self.assertEqual(initial["coverage_days"], [])
        self.assertIsNone(initial["last_run"])

        # After a run with rotation and archiving
        self.gw_log.write_bytes(b"a" * 80)
        (self.tmp_src / "openclaw-2026-12-07.log").write_text("day 7\n")
        (self.home_src / "openclaw-2026-12-08.log").write_text("day 8\n")
        self.manager.run()
        self.gw_log.write_bytes(b"fresh\n")

        snap = self.manager.status()
        self.assertTrue(snap["gateway_log"]["exists"])
        self.assertEqual(snap["gateway_log"]["bytes"], 6)
        self.assertEqual(snap["gateway_log"]["generations"], 1)
        self.assertEqual(snap["gateway_log"]["generation_files"][0]["name"], "gateway.log.1")
        self.assertEqual(snap["gateway_log"]["generation_files"][0]["mode"], "0o600")
        self.assertEqual(snap["archive_dir_mode"], "0o700")
        self.assertEqual(
            snap["retained_files"],
            ["openclaw-2026-12-07.tmp.log", "openclaw-2026-12-08.openclaw.log"],
        )
        self.assertEqual(snap["retained_count"], 2)
        self.assertEqual(snap["coverage_days"], ["2026-12-07", "2026-12-08"])
        self.assertEqual(snap["last_run"], self.now)
        self.assertTrue(snap["last_status"]["ok"])


if __name__ == "__main__":
    unittest.main()
