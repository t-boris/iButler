"""BUG-043: the OpenAI key found in openclaw.json goes to the one process that needs it, not into the renderer's environment.

``_tts_openai`` used to set ``os.environ["OPENAI_API_KEY"]``, so every later child of the renderer (ffmpeg, ffprobe, the
notifier) inherited the key. The key is now part of the speech command's own environment only. Dummy values only.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lib import news_video

DUMMY = "dummy-key-not-a-secret"
REAL_RUN = news_video._run              # the tests below replace news_video._run; this is the real one


class OpenAIKeyScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("OPENAI_API_KEY", None)
        self.calls: list[tuple[list[str], dict | None]] = []

        def fake_run(command, *, timeout=600, capture=True, env=None):
            self.calls.append((command, env))
            return mock.Mock(stdout="")

        for target, replacement in (("_run", fake_run), ("_convert_audio", mock.Mock()),
                                    ("_paid_budget_authorized", mock.Mock())):
            patcher = mock.patch.object(news_video, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.out = Path(tempfile.mkdtemp()) / "a.wav"

    def speak(self) -> None:
        news_video._tts_openai("Hello there.", self.out, voice="cedar", approval="user:test", max_usd=1.0)

    def test_the_key_from_the_config_reaches_only_the_speech_command(self) -> None:
        with mock.patch.object(news_video, "_openai_key_from_openclaw_config", return_value=DUMMY):
            self.speak()
        ((command, env),) = self.calls
        self.assertEqual(env["OPENAI_API_KEY"], DUMMY)
        self.assertIn("speak", command)
        self.assertNotIn("OPENAI_API_KEY", os.environ)

    def test_a_later_child_process_does_not_inherit_it(self) -> None:
        with mock.patch.object(news_video, "_openai_key_from_openclaw_config", return_value=DUMMY):
            self.speak()
        later = REAL_RUN(["/usr/bin/env"]).stdout           # what ffmpeg or the notifier would inherit afterwards
        self.assertNotIn(DUMMY, later)
        self.assertNotIn("OPENAI_API_KEY", later)

    def test_a_key_already_in_the_environment_is_used_and_left_alone(self) -> None:
        os.environ["OPENAI_API_KEY"] = "env-key-not-a-secret"
        with mock.patch.object(news_video, "_openai_key_from_openclaw_config", return_value=DUMMY) as config:
            self.speak()
        ((_, env),) = self.calls
        self.assertEqual(env["OPENAI_API_KEY"], "env-key-not-a-secret")
        config.assert_not_called()
        self.assertEqual(os.environ["OPENAI_API_KEY"], "env-key-not-a-secret")

    def test_no_key_anywhere_means_no_speech_call(self) -> None:
        with mock.patch.object(news_video, "_openai_key_from_openclaw_config", return_value=None):
            with self.assertRaises(news_video.RenderError):
                self.speak()
        self.assertEqual(self.calls, [])


class RunEnvironmentTest(unittest.TestCase):
    """The real ``_run`` passes an explicit environment to its child and the default child sees the process environment."""

    def test_an_explicit_environment_reaches_the_child_and_nothing_else_does(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("BUTLER_TEST_SCOPED", None)
            scoped = REAL_RUN(["/usr/bin/env"], env={**os.environ, "BUTLER_TEST_SCOPED": "yes"}).stdout
            plain = REAL_RUN(["/usr/bin/env"]).stdout
        self.assertIn("BUTLER_TEST_SCOPED=yes", scoped)
        self.assertNotIn("BUTLER_TEST_SCOPED", plain)


if __name__ == "__main__":
    unittest.main()
