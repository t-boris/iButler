"""A render must outlive the worker that started it (2026-12-03: the Claude Bash tool stops at 10 minutes,
a Butler render takes 15-23 minutes, the worker's session ended and took the render with it)."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from lib import news_video as nv

FAKE_RENDER = (
    "import json, pathlib, sys, time\n"
    "run = pathlib.Path(sys.argv[1]); delay = float(sys.argv[2]); code = int(sys.argv[3])\n"
    "print('rendering', flush=True); time.sleep(delay)\n"
    "if code:\n"
    "    print('render failed: boom', file=sys.stderr); sys.exit(code)\n"
    "run.mkdir(parents=True, exist_ok=True)\n"
    "(run / 'run.json').write_text(json.dumps({'status': 'rendered', 'video': str(run / 'episode.mp4')}))\n"
    "(run / 'SUCCESS').write_text('ok')\n"
)


class DetachedRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run_dir = Path(self.temp.name) / "runs" / "daily-test"
        self.run_dir.parent.mkdir(parents=True)

    def command(self, delay: float, code: int = 0) -> list[str]:
        return [sys.executable, "-c", FAKE_RENDER, str(self.run_dir), str(delay), str(code)]

    def test_started_render_runs_on_and_is_reported_when_done(self) -> None:
        started = nv.start_detached_render(self.command(0.6), self.run_dir)
        self.assertEqual("started", started["status"])
        self.assertEqual("running", nv.render_status(self.run_dir)["status"])
        done = nv.wait_for_render(self.run_dir, timeout=20, poll=0.1)
        self.assertEqual("rendered", done["status"])
        self.assertEqual("rendered", done["run"]["status"])
        self.assertIn("rendering", Path(started["log"]).read_text())

    def test_wait_returns_running_when_its_budget_is_spent(self) -> None:
        nv.start_detached_render(self.command(3), self.run_dir)
        begin = time.monotonic()
        status = nv.wait_for_render(self.run_dir, timeout=0.3, poll=0.1)
        self.assertLess(time.monotonic() - begin, 2.5)
        self.assertEqual("running", status["status"])
        self.assertEqual("rendered", nv.wait_for_render(self.run_dir, timeout=20, poll=0.1)["status"])

    def test_failure_reports_exit_code_and_log_tail(self) -> None:
        nv.start_detached_render(self.command(0.1, code=5), self.run_dir)
        failed = nv.wait_for_render(self.run_dir, timeout=20, poll=0.1)
        self.assertEqual("failed", failed["status"])
        self.assertEqual(5, failed["exit_code"])
        self.assertIn("boom", failed["log_tail"])

    def test_a_second_start_does_not_spawn_a_second_render(self) -> None:
        first = nv.start_detached_render(self.command(1.5), self.run_dir)
        second = nv.start_detached_render(self.command(0.1, code=9), self.run_dir)
        self.assertEqual("running", second["status"])
        self.assertEqual(first["pid"], second["pid"])
        self.assertEqual("rendered", nv.wait_for_render(self.run_dir, timeout=20, poll=0.1)["status"])

    def test_a_render_killed_without_exit_status_is_interrupted(self) -> None:
        nv.start_detached_render(self.command(30), self.run_dir)
        pid = nv.render_status(self.run_dir)["pid"]
        import os
        import signal
        os.killpg(pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while nv.render_status(self.run_dir)["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual("interrupted", nv.render_status(self.run_dir)["status"])

    def test_nothing_started(self) -> None:
        self.assertEqual("not-started", nv.render_status(self.run_dir)["status"])

    # 2026-12-03: recovering agents ran `nohup ... & echo $! > <run>.render.pid` themselves; `wait` must
    # read such a bare pid instead of crashing, and must not mistake a reused pid for a render.
    def write_bare_pid(self, pid: int) -> Path:
        path = self.run_dir.with_name(f"{self.run_dir.name}.render.pid")
        path.write_text(f"{pid}\n")
        return path

    def test_a_bare_pid_of_a_live_render_is_running(self) -> None:
        import subprocess
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        time.sleep(1.1)  # `ps` reports start times in whole seconds
        self.write_bare_pid(process.pid)
        status = nv.render_status(self.run_dir)
        self.assertEqual("running", status["status"])
        self.assertEqual(process.pid, status["pid"])

    def test_a_bare_pid_written_before_the_process_started_is_a_reused_pid(self) -> None:
        import os
        import subprocess
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        record = self.write_bare_pid(process.pid)
        an_hour_ago = time.time() - 3600
        os.utime(record, (an_hour_ago, an_hour_ago))
        self.assertEqual("interrupted", nv.render_status(self.run_dir)["status"])

    def test_a_finished_foreign_render_is_rendered_not_interrupted(self) -> None:
        self.write_bare_pid(999_999)
        self.run_dir.mkdir()
        (self.run_dir / "run.json").write_text(json.dumps({"status": "rendered"}))
        (self.run_dir / "SUCCESS").write_text("ok")
        self.assertEqual("rendered", nv.render_status(self.run_dir)["status"])

    def test_an_unreadable_pid_record_is_ignored(self) -> None:
        self.run_dir.with_name(f"{self.run_dir.name}.render.pid").write_text("[1, 2]")
        self.assertEqual("not-started", nv.render_status(self.run_dir)["status"])
        started = nv.start_detached_render(self.command(0.1), self.run_dir)
        self.assertEqual("started", started["status"])
        self.assertEqual("rendered", nv.wait_for_render(self.run_dir, timeout=20, poll=0.1)["status"])

    def test_render_cli_arguments_drop_only_detach(self) -> None:
        argv = ["render", "ep.json", "--detach", "--tts", "openai", "--max-usd", "2.50"]
        self.assertEqual(["render", "ep.json", "--tts", "openai", "--max-usd", "2.50"], nv.detached_render_argv(argv))


class FallbackRunMetadataTests(unittest.TestCase):
    def test_run_metadata_lists_voice_fallbacks(self) -> None:
        warning = nv._voice_fallback_warning("lead", "openai cedar", "macos Milena", "HTTP 503")
        fallbacks = nv.voice_fallbacks(["scene intro: Veo asset absent, used graphic fallback", warning])
        self.assertEqual([{"scene": "lead", "requested": "openai cedar", "used": "macos Milena",
                           "reason": "HTTP 503"}], fallbacks)
        json.dumps(fallbacks)

    def test_telegram_caption_carries_the_notice(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            episode = nv.make_demo_episode("daily", compact=True)
            episode["scenes"] = episode["scenes"][:2]
            episode_path = root / "episode.json"
            episode_path.write_text(json.dumps(episode, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(nv, "RUNS_ROOT", root / "runs"):
                run_dir = nv.RUNS_ROOT / episode["episode_id"]
                nv.render_episode(episode_path, output_dir=run_dir, tts="none")
                clean = nv.publish_run(run_dir, approval=None, target="9990001", dry_run=True)
                self.assertNotIn("⚠️", clean["video_message"])
                meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
                self.assertEqual([], meta["voice_fallbacks"])
                self.assertEqual(len(episode["scenes"]), meta["scene_count"])
                warning = nv._voice_fallback_warning(episode["scenes"][0]["id"], "openai cedar", "macos Milena",
                                                     "HTTP 503")
                meta["warnings"].append(warning)
                meta["voice_fallbacks"] = nv.voice_fallbacks(meta["warnings"])
                (run_dir / "run.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
                degraded = nv.publish_run(run_dir, approval=None, target="9990001", dry_run=True)
            self.assertIn("⚠️ Озвучка частично запасным голосом: 1 из 2 сцен", degraded["video_message"])
            self.assertIn("macOS Milena вместо OpenAI cedar", degraded["video_message"])


if __name__ == "__main__":
    unittest.main()
