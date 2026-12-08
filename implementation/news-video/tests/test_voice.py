"""Narration voice: what is spoken, how edge-tts is retried, and how a failing voice degrades.

Portable on purpose: `from lib import news_video` resolves to whichever renderer copy is first
on sys.path, so the same tests run against the Bamberg workspace copy:

    cd <any dir without lib/> && PYTHONPATH=~/.openclaw/workspace-bamberg-news \
        /opt/miniconda3/bin/python -m unittest discover -s <repo>/implementation/news-video/tests -p test_voice.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from lib import news_video as nv


def _texts(script: list[dict]) -> list[str]:
    return [part["text"] for part in script if part["kind"] == "text"]


class NarrationScriptTests(unittest.TestCase):
    """2026-12-03: «…минимума[pause:0.3]. Также…» left a lone "." that macOS read as «точка»."""

    def test_marker_before_punctuation_leaves_no_punctuation_only_part(self) -> None:
        script = nv._narration_script(
            "К вечеру изменилось почти всё[pause:0.3]. Также отставка[breath], и всё… [pause] — итог."
        )
        self.assertEqual(["К вечеру изменилось почти всё", "Также отставка", "и всё…", "итог."], _texts(script))
        for text in _texts(script):
            self.assertRegex(text, r"\w", text)

    def test_pauses_are_kept_where_markers_were(self) -> None:
        script = nv._narration_script("Первое[pause:0.3]. Второе.")
        self.assertEqual(
            [{"kind": "text", "text": "Первое"}, {"kind": "pause", "seconds": 0.3}, {"kind": "text", "text": "Второе."}],
            script,
        )

    def test_trailing_and_repeated_punctuation_after_markers_disappears(self) -> None:
        self.assertEqual(["Конец"], _texts(nv._narration_script("Конец[pause]. [breath]. ")))
        self.assertEqual(["Один", "Два"], _texts(nv._narration_script("Один[pause]... [breath]!? Два")))

    def test_a_minus_sign_is_not_punctuation(self) -> None:
        self.assertEqual(["Ночью", "-4,5 градуса."], _texts(nv._narration_script("Ночью[pause] -4,5 градуса.")))

    def test_plain_sentences_are_unchanged(self) -> None:
        script = nv._narration_script("Биткоин упал на 11%. Рынки закрылись в минусе!")
        self.assertEqual(["Биткоин упал на 11%.", "Рынки закрылись в минусе!"], _texts(script))


class _ToneFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tone_wav = self.root / "tone.wav"
        self.tone_mp3 = self.root / "tone.mp3"
        for path in (self.tone_wav, self.tone_mp3):
            subprocess.run(
                [nv.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-ar", "24000", str(path)],
                check=True,
            )

    def speak(self, *args, **kwargs) -> None:
        out = args[1] if len(args) > 1 else kwargs.get("out_path")
        shutil.copyfile(self.tone_wav, out)


class EdgeRetryTests(_ToneFixture):
    def fake_edge(self, failures: int) -> tuple[types.ModuleType, list[str]]:
        calls: list[str] = []
        tone = self.tone_mp3

        class Communicate:
            def __init__(self, text, voice, rate="+0%"):
                self.text = text

            async def save(self, path):
                calls.append(self.text)
                if len(calls) <= failures:
                    raise RuntimeError("The service closed the connection before sending any audio")
                shutil.copyfile(tone, path)

        return types.SimpleNamespace(Communicate=Communicate), calls

    def test_transient_failure_is_retried(self) -> None:
        module, calls = self.fake_edge(failures=1)
        out = self.root / "edge.wav"
        with mock.patch.dict(sys.modules, {"edge_tts": module}), mock.patch.object(nv, "EDGE_TTS_RETRY_SECONDS", 0):
            nv._tts_edge("Проверка голоса.", out, voice=nv.EDGE_TTS_DEFAULT_VOICE, rate=175, tempo=1.0)
        self.assertEqual(["Проверка голоса.", "Проверка голоса."], calls)
        self.assertGreater(nv._duration(out), 0.5)

    def test_persistent_failure_raises_after_the_last_attempt(self) -> None:
        module, calls = self.fake_edge(failures=99)
        with mock.patch.dict(sys.modules, {"edge_tts": module}), mock.patch.object(nv, "EDGE_TTS_RETRY_SECONDS", 0):
            with self.assertRaisesRegex(nv.RenderError, "edge-tts"):
                nv._tts_edge("Проверка.", self.root / "x.wav", voice=nv.EDGE_TTS_DEFAULT_VOICE, rate=175, tempo=1.0)
        self.assertEqual(nv.EDGE_TTS_ATTEMPTS, len(calls))

    def test_lone_punctuation_never_reaches_the_service(self) -> None:
        module, calls = self.fake_edge(failures=0)
        with mock.patch.dict(sys.modules, {"edge_tts": module}), mock.patch.object(nv, "EDGE_TTS_RETRY_SECONDS", 0):
            nv._tts_edge("Первое[pause:0.3]. Второе.", self.root / "y.wav", voice=nv.EDGE_TTS_DEFAULT_VOICE,
                         rate=175, tempo=1.0)
        self.assertEqual(["Первое", "Второе."], calls)

    def test_a_voice_that_failed_a_scene_gets_one_attempt_until_it_works_again(self) -> None:
        # 2026-12-03 live render: the free service was down for minutes; full retries in every
        # scene pushed a 3-minute Bamberg render towards the agent's 10-minute shell limit.
        # BUG-034: health is tracked per provider:voice, probes once on scene 2, recovers if back,
        # and trips a render-wide circuit breaker after consecutive failed scenes.
        test_voice = "en-US-GuyNeural"
        key = f"edge:{test_voice}"

        def scene(n: int) -> dict:
            return {"id": f"s{n}", "narration": f"Сцена {n}."}

        # Recovery path: fails scene 1 (full retries), probes once on scene 2 and clears health.
        module, calls = self.fake_edge(failures=nv.EDGE_TTS_ATTEMPTS)
        health: dict[str, object] = {}
        with mock.patch.dict(sys.modules, {"edge_tts": module}), mock.patch.object(nv, "EDGE_TTS_RETRY_SECONDS", 0), \
             mock.patch.object(nv, "_tts_macos", side_effect=lambda text, out, **kw: shutil.copyfile(self.tone_wav, out)):
            def voice(n: int) -> list[str]:
                return nv.make_scene_audio(scene(n), self.root / f"recover-{n}.wav", tts="edge", voice=test_voice,
                                           rate=175, approval=None, max_usd=None, tempo=1.0, voice_health=health)[1]
            first = voice(1)    # full retries, then the backup voice
            self.assertEqual(nv.EDGE_TTS_ATTEMPTS, len(calls))
            self.assertIn(key, health)
            second = voice(2)   # service is back on the single probe attempt
            self.assertEqual(nv.EDGE_TTS_ATTEMPTS + 1, len(calls))
            self.assertNotIn(key, health)
        self.assertEqual(1, len(nv.voice_fallbacks(first)))
        self.assertEqual([], nv.voice_fallbacks(second))

        # Persistent failure path: scene 2 gets only 1 probe attempt, then circuit breaker opens on scene 3.
        module, calls = self.fake_edge(failures=nv.EDGE_TTS_ATTEMPTS + 10)
        health = {}
        with mock.patch.dict(sys.modules, {"edge_tts": module}), mock.patch.object(nv, "EDGE_TTS_RETRY_SECONDS", 0), \
             mock.patch.object(nv, "_tts_macos", side_effect=lambda text, out, **kw: shutil.copyfile(self.tone_wav, out)):
            def voice(n: int) -> list[str]:
                return nv.make_scene_audio(scene(n), self.root / f"trip-{n}.wav", tts="edge", voice=test_voice,
                                           rate=175, approval=None, max_usd=None, tempo=1.0, voice_health=health)[1]
            first = voice(1)    # full retries, then macOS backup
            self.assertEqual(nv.EDGE_TTS_ATTEMPTS, len(calls))
            self.assertIn(key, health)
            second = voice(2)   # one probe attempt only, still down -> trips circuit breaker
            self.assertEqual(nv.EDGE_TTS_ATTEMPTS + 1, len(calls))
            third = voice(3)    # circuit open -> skipped with zero edge attempts
            self.assertEqual(nv.EDGE_TTS_ATTEMPTS + 1, len(calls))
        self.assertEqual(1, len(nv.voice_fallbacks(first)))
        self.assertEqual(1, len(nv.voice_fallbacks(second)))
        self.assertEqual(1, len(nv.voice_fallbacks(third)))


class VoiceFallbackTests(_ToneFixture):
    """Owner 2026-12-03: when the voice fails, publish with the backup voice and tell him."""

    scene = {"id": "lead", "narration": "Главная новость дня."}

    def audio(self, tts: str, voice: str, *, edge_allowed: bool = True):
        return nv.make_scene_audio(self.scene, self.root / "scene.wav", tts=tts, voice=voice, rate=175,
                                   approval="test", max_usd=1, tempo=1.0, edge_allowed=edge_allowed)

    def test_openai_failure_uses_the_offline_voice_when_edge_export_is_not_allowed(self) -> None:
        with mock.patch.object(nv, "_tts_openai", side_effect=nv.RenderError("HTTP 503")), \
             mock.patch.object(nv, "_tts_edge") as edge, mock.patch.object(nv, "_tts_macos", side_effect=self.speak):
            seconds, warnings = self.audio("openai", "cedar", edge_allowed=False)
        edge.assert_not_called()
        self.assertGreater(seconds, 1.0)
        [fallback] = nv.voice_fallbacks(warnings)
        self.assertEqual(("lead", "openai cedar", f"macos {nv.MACOS_FALLBACK_VOICE}"),
                         (fallback["scene"], fallback["requested"], fallback["used"]))
        self.assertIn("HTTP 503", fallback["reason"])

    def test_openai_failure_prefers_the_neural_edge_voice_when_allowed(self) -> None:
        with mock.patch.object(nv, "_tts_openai", side_effect=nv.RenderError("timeout")), \
             mock.patch.object(nv, "_tts_edge", side_effect=self.speak), mock.patch.object(nv, "_tts_macos") as macos:
            _, warnings = self.audio("openai", "cedar", edge_allowed=True)
        macos.assert_not_called()
        self.assertEqual(f"edge {nv.EDGE_TTS_DEFAULT_VOICE}", nv.voice_fallbacks(warnings)[0]["used"])

    def test_edge_failure_falls_back_to_macos(self) -> None:
        with mock.patch.object(nv, "_tts_edge", side_effect=nv.RenderError("403")), \
             mock.patch.object(nv, "_tts_macos", side_effect=self.speak):
            _, warnings = self.audio("edge", nv.EDGE_TTS_DEFAULT_VOICE)
        [fallback] = nv.voice_fallbacks(warnings)
        self.assertEqual(f"edge {nv.EDGE_TTS_DEFAULT_VOICE}", fallback["requested"])
        self.assertIn("403", fallback["reason"])

    def test_the_requested_voice_records_no_fallback(self) -> None:
        with mock.patch.object(nv, "_tts_openai", side_effect=self.speak):
            _, warnings = self.audio("openai", "cedar")
        self.assertEqual([], nv.voice_fallbacks(warnings))
        self.assertEqual([], warnings)

    def test_no_voice_at_all_is_an_error_not_a_silent_video(self) -> None:
        with mock.patch.object(nv, "_tts_edge", side_effect=nv.RenderError("403")), \
             mock.patch.object(nv, "_tts_macos", side_effect=nv.RenderError("say failed")):
            with self.assertRaisesRegex(nv.RenderError, "narration unavailable"):
                self.audio("edge", nv.EDGE_TTS_DEFAULT_VOICE)

    def test_a_missing_paid_approval_is_never_papered_over(self) -> None:
        with mock.patch.object(nv, "_tts_openai", side_effect=nv.PaidAPIApprovalRequired("approval")), \
             mock.patch.object(nv, "_tts_macos") as macos:
            with self.assertRaises(nv.PaidAPIApprovalRequired):
                self.audio("openai", "cedar")
        macos.assert_not_called()

    def test_a_fallback_is_not_a_narration_failure(self) -> None:
        fallback = nv._voice_fallback_warning("lead", "openai cedar", "macos Milena", "OpenAI TTS failed: 503")
        self.assertFalse(nv._narration_failed([fallback]))
        self.assertTrue(nv._narration_failed(["scene lead: caption-only; TTS disabled"]))


class DegradationNoticeTests(unittest.TestCase):
    def meta(self, warnings: list[str]) -> dict:
        return {"episode_id": "daily-2026-12-03-evening", "warnings": warnings,
                "voice_fallbacks": nv.voice_fallbacks(warnings), "scene_count": 22}

    def test_no_notice_without_a_fallback(self) -> None:
        self.assertIsNone(nv.voice_degradation_notice(self.meta(["scene intro: Veo asset absent"])))

    def test_notice_names_the_voices_the_share_and_the_reason(self) -> None:
        warnings = [nv._voice_fallback_warning(f"s{i}", "openai cedar", "macos Milena", "HTTP 503 from OpenAI")
                    for i in range(5)]
        notice = nv.voice_degradation_notice(self.meta(warnings))
        self.assertIn("5 из 22", notice)
        self.assertIn("Milena", notice)
        self.assertIn("cedar", notice)
        self.assertIn("HTTP 503", notice)


class OwnerNoticeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.calls = root / "calls.txt"
        notifier = root / "notify"
        notifier.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.calls}"\n', encoding="utf-8")
        notifier.chmod(0o755)
        patcher = mock.patch.object(nv, "OWNER_NOTIFY", notifier)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_dir = root / "bamberg-news-2026-12-03-evening"
        (self.run_dir / "render").mkdir(parents=True)

    def meta(self, warnings: list[str]) -> dict:
        return {"episode_id": self.run_dir.name, "profile": "bamberg-daily", "scene_count": 9,
                "warnings": warnings, "voice_fallbacks": nv.voice_fallbacks(warnings)}

    def test_a_degraded_render_tells_boris_once(self) -> None:
        warning = nv._voice_fallback_warning("weather", f"edge {nv.EDGE_TTS_DEFAULT_VOICE}", "macos Milena",
                                             "edge-tts synthesis failed after 3 attempts: 403")
        self.assertEqual("sent", nv.notify_voice_degradation(self.run_dir, self.meta([warning])))
        self.assertEqual("already-sent", nv.notify_voice_degradation(self.run_dir, self.meta([warning])))
        [line] = self.calls.read_text(encoding="utf-8").splitlines()
        self.assertTrue(line.startswith("[Bamberg News] bamberg-news-2026-12-03-evening: ⚠️"), line)
        self.assertIn("1 из 9 сцен", line)

    def test_a_clean_render_sends_nothing(self) -> None:
        self.assertEqual("not-needed", nv.notify_voice_degradation(self.run_dir, self.meta([])))
        self.assertFalse(self.calls.exists())

    def test_a_missing_notifier_never_fails_the_render(self) -> None:
        warning = nv._voice_fallback_warning("lead", "openai cedar", "macos Milena", "HTTP 503")
        with mock.patch.object(nv, "OWNER_NOTIFY", Path("/nonexistent/butler-notify")):
            self.assertTrue(nv.notify_voice_degradation(self.run_dir, self.meta([warning])).startswith("failed"))


if __name__ == "__main__":
    unittest.main()
