"""BUG-043: news-video owner target resolution via shared runtime.json and Path.home()-relative defaults."""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from lib import news_video


class NewsVideoRuntimeConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "nv-home"
        self.home.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_owner_telegram_id_precedence_and_fail_closed(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True), \
             mock.patch.object(Path, "home", return_value=self.home):
            self.assertIsNone(news_video._default_owner_telegram_id())

            oc = self.home / ".openclaw/openclaw.json"
            oc.parent.mkdir(parents=True)
            oc.write_text(json.dumps({
                "channels": {"telegram": {"accounts": {"butler": {"allowFrom": ["444111"]}}}}
            }))
            self.assertEqual(news_video._default_owner_telegram_id(), "444111")

            cfg = self.home / ".local/share/butler-core/runtime.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({"schema": 1, "owner_telegram_id": "555222"}))
            self.assertEqual(news_video._default_owner_telegram_id(), "555222")

        with mock.patch.dict(os.environ, {"HOME": str(self.home), "BUTLER_OWNER_TELEGRAM_ID": "666333"}, clear=True), \
             mock.patch.object(Path, "home", return_value=self.home):
            self.assertEqual(news_video._default_owner_telegram_id(), "666333")

    def test_schema_true_and_null_openclaw_fields_fail_closed(self) -> None:
        cfg = self.home / ".local/share/butler-core/runtime.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"schema": True, "owner_telegram_id": "555222"}))
        oc = self.home / ".openclaw/openclaw.json"
        oc.parent.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True), \
             mock.patch.object(Path, "home", return_value=self.home):
            for payload in ([], {"channels": None}, {"channels": {"telegram": {"accounts": None}}}):
                oc.write_text(json.dumps(payload))
                self.assertIsNone(news_video._default_owner_telegram_id())

    def test_publish_run_fails_closed_when_no_target_is_configured(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True), \
             mock.patch.object(Path, "home", return_value=self.home):
            with self.assertRaisesRegex(news_video.ValidationError, "not configured"):
                news_video.publish_run(
                    self.home / "nonexistent-run",
                    approval="user:test",
                    dry_run=True,
                    now=dt.datetime(2026, 7, 17, 15, 0, tzinfo=dt.timezone.utc),
                )

    def test_default_paths_are_under_current_home(self) -> None:
        self.assertEqual(news_video.DEFAULT_WORKSPACE, Path.home() / ".openclaw" / "workspace-butler")
        self.assertEqual(news_video.OWNER_NOTIFY, Path.home() / ".openclaw" / "workspace-butler" / "bin" / "butler-notify")
        self.assertEqual(news_video.OPENCLAW_MEDIA_STAGING, Path.home() / ".openclaw" / "media" / "news-video")
        self.assertEqual(
            news_video.OPENAI_TTS_CLI,
            str(Path.home() / ".codex" / "skills" / "speech" / "scripts" / "text_to_speech.py"),
        )
        try:
            butler_broll = importlib.import_module("lib.butler_broll")
        except ModuleNotFoundError as exc:
            if exc.name != "requests":
                raise
            with mock.patch.dict(sys.modules, {"requests": types.ModuleType("requests")}):
                butler_broll = importlib.import_module("lib.butler_broll")
                self.addCleanup(sys.modules.pop, "lib.butler_broll", None)
        self.assertEqual(butler_broll.BROLL_DIR, Path.home() / ".openclaw" / "workspace-butler" / "assets" / "broll")


if __name__ == "__main__":
    unittest.main()
