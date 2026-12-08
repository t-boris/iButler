"""BUG-034: Neural Multilingual edge-tts fallback chain, per-voice health isolation,
and render-wide circuit breaker.

Pure unit tests using a fake ``edge_tts`` module and fake audio helpers — no network
access and no external ffmpeg invocation required.
"""
from __future__ import annotations

import contextlib
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

try:
    from lib import news_video as nv
except ImportError:
    sys.path.append(str(Path(__file__).resolve().parents[1]))
    from lib import news_video as nv


class ConnectionClosedBeforeAudio(RuntimeError):
    """Stand-in for the WebSocket 1006 error raised by edge-tts 7.4.2 on ru-RU voices."""


def _make_fake_edge(handler):
    """Build a fake ``edge_tts`` module that records ``(voice, text)`` calls."""
    calls: list[tuple[str, str]] = []

    class Communicate:
        def __init__(self, text: str, voice: str, rate: str = "+0%"):
            self.text = text
            self.voice = voice
            self.rate = rate

        async def save(self, path: str) -> None:
            calls.append((self.voice, self.text))
            handler(self.voice, self.text, Path(path), calls)

    return types.SimpleNamespace(Communicate=Communicate), calls


class EdgeVoiceChainTests(unittest.TestCase):
    def test_dmitry_chain_places_multilingual_male_voices_before_macos(self) -> None:
        self.assertEqual(
            [
                ("edge", "ru-RU-DmitryNeural"),
                ("edge", "en-US-AndrewMultilingualNeural"),
                ("edge", "en-US-BrianMultilingualNeural"),
                ("macos", nv.MACOS_FALLBACK_VOICE),
            ],
            nv._voice_chain("edge", "ru-RU-DmitryNeural", True),
        )

    def test_svetlana_chain_places_multilingual_female_voices_before_macos(self) -> None:
        self.assertEqual(
            [
                ("edge", "ru-RU-SvetlanaNeural"),
                ("edge", "en-US-AvaMultilingualNeural"),
                ("edge", "en-US-EmmaMultilingualNeural"),
                ("macos", nv.MACOS_FALLBACK_VOICE),
            ],
            nv._voice_chain("edge", "ru-RU-SvetlanaNeural", True),
        )

    def test_unmapped_edge_voice_falls_back_directly_to_macos(self) -> None:
        self.assertEqual(
            [("edge", "en-US-GuyNeural"), ("macos", nv.MACOS_FALLBACK_VOICE)],
            nv._voice_chain("edge", "en-US-GuyNeural", True),
        )

    def test_openai_chain_respects_edge_allowed(self) -> None:
        self.assertEqual(
            [("openai", "cedar"), ("macos", nv.MACOS_FALLBACK_VOICE)],
            nv._voice_chain("openai", "cedar", False),
        )
        self.assertEqual(
            [
                ("openai", "cedar"),
                ("edge", "ru-RU-DmitryNeural"),
                ("edge", "en-US-AndrewMultilingualNeural"),
                ("edge", "en-US-BrianMultilingualNeural"),
                ("macos", nv.MACOS_FALLBACK_VOICE),
            ],
            nv._voice_chain("openai", "cedar", True),
        )

    def test_duplicate_fallback_voice_is_never_repeated(self) -> None:
        custom = {"ru-RU-DmitryNeural": ("ru-RU-DmitryNeural", "en-US-AndrewMultilingualNeural", "en-US-AndrewMultilingualNeural")}
        with mock.patch.object(nv, "EDGE_TTS_FALLBACK_VOICES", custom):
            self.assertEqual(
                [
                    ("edge", "ru-RU-DmitryNeural"),
                    ("edge", "en-US-AndrewMultilingualNeural"),
                    ("macos", nv.MACOS_FALLBACK_VOICE),
                ],
                nv._voice_chain("edge", "ru-RU-DmitryNeural", True),
            )


class EdgeVoiceFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    @contextlib.contextmanager
    def _patched_audio_pipeline(self, fake_edge_module: types.SimpleNamespace, macos_calls: list[str] | None = None):
        def fake_convert(src: Path, dst: Path, *, tempo: float = nv.TTS_TEMPO) -> None:
            shutil.copyfile(src, dst)

        def fake_concat(parts: list[Path], out_path: Path) -> None:
            out_path.write_bytes(b"".join(part.read_bytes() for part in parts))

        def fake_macos(text: str, out_path: Path, *, voice: str, rate: int, tempo: float = nv.TTS_TEMPO) -> None:
            if macos_calls is not None:
                macos_calls.append(voice)
            out_path.write_bytes(f"macos:{voice}:{text}".encode("utf-8"))

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(sys.modules, {"edge_tts": fake_edge_module}))
            stack.enter_context(mock.patch.object(nv, "EDGE_TTS_RETRY_SECONDS", 0))
            stack.enter_context(mock.patch.object(nv, "_duration", return_value=2.5))
            stack.enter_context(mock.patch.object(nv, "_convert_audio", side_effect=fake_convert))
            stack.enter_context(mock.patch.object(nv, "_write_audio_concat", side_effect=fake_concat))
            stack.enter_context(mock.patch.object(nv, "_require_audible_audio", return_value=None))
            stack.enter_context(mock.patch.object(nv, "_tts_macos", side_effect=fake_macos))
            yield

    @staticmethod
    def _scene(scene_id: str = "bamberg-1") -> dict[str, object]:
        return {
            "id": scene_id,
            "narration": "В Бамберге городской совет одобрил обновлённый план благоустройства набережной.",
            "duration_hint": 2.0,
        }

    def test_dmitry_ws_1006_falls_back_to_andrew_not_macos(self) -> None:
        def handler(voice: str, text: str, path: Path, _calls: list) -> None:
            if voice == "ru-RU-DmitryNeural":
                raise ConnectionClosedBeforeAudio("close code 1006, received turn.start, response")
            path.write_bytes(f"edge:{voice}:{text}".encode("utf-8"))

        module, calls = _make_fake_edge(handler)
        macos_calls: list[str] = []
        out = self.root / "s1.wav"
        with self._patched_audio_pipeline(module, macos_calls):
            seconds, warnings = nv.make_scene_audio(
                self._scene(), out, tts="edge", voice="ru-RU-DmitryNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0,
            )

        self.assertTrue(out.is_file())
        self.assertIn(b"edge:en-US-AndrewMultilingualNeural:", out.read_bytes())
        self.assertGreater(seconds, 2.0)
        self.assertEqual([], macos_calls)
        self.assertEqual(
            ["ru-RU-DmitryNeural"] * nv.EDGE_TTS_ATTEMPTS + ["en-US-AndrewMultilingualNeural"],
            [voice for voice, _ in calls],
        )
        [fallback] = nv.voice_fallbacks(warnings)
        self.assertEqual("bamberg-1", fallback["scene"])
        self.assertEqual("edge ru-RU-DmitryNeural", fallback["requested"])
        self.assertEqual("edge en-US-AndrewMultilingualNeural", fallback["used"])
        self.assertIn("close code 1006", fallback["reason"])

    def test_svetlana_ws_1006_falls_back_to_ava_not_macos(self) -> None:
        def handler(voice: str, text: str, path: Path, _calls: list) -> None:
            if voice == "ru-RU-SvetlanaNeural":
                raise ConnectionClosedBeforeAudio("close code 1006")
            path.write_bytes(f"edge:{voice}".encode("utf-8"))

        module, calls = _make_fake_edge(handler)
        macos_calls: list[str] = []
        out = self.root / "svetlana.wav"
        with self._patched_audio_pipeline(module, macos_calls):
            _, warnings = nv.make_scene_audio(
                self._scene("s-fem"), out, tts="edge", voice="ru-RU-SvetlanaNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0,
            )

        self.assertEqual([], macos_calls)
        [fallback] = nv.voice_fallbacks(warnings)
        self.assertEqual("edge ru-RU-SvetlanaNeural", fallback["requested"])
        self.assertEqual("edge en-US-AvaMultilingualNeural", fallback["used"])
        self.assertEqual("en-US-AvaMultilingualNeural", calls[-1][0])

    def test_dmitry_and_andrew_failure_falls_back_to_brian(self) -> None:
        def handler(voice: str, text: str, path: Path, _calls: list) -> None:
            if voice in ("ru-RU-DmitryNeural", "en-US-AndrewMultilingualNeural"):
                raise ConnectionClosedBeforeAudio(f"{voice} close code 1006")
            path.write_bytes(f"edge:{voice}".encode("utf-8"))

        module, calls = _make_fake_edge(handler)
        macos_calls: list[str] = []
        out = self.root / "brian.wav"
        with self._patched_audio_pipeline(module, macos_calls):
            _, warnings = nv.make_scene_audio(
                self._scene("s-brian"), out, tts="edge", voice="ru-RU-DmitryNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0,
            )

        self.assertEqual([], macos_calls)
        self.assertIn(b"edge:en-US-BrianMultilingualNeural", out.read_bytes())
        [fallback] = nv.voice_fallbacks(warnings)
        self.assertEqual("edge ru-RU-DmitryNeural", fallback["requested"])
        self.assertEqual("edge en-US-BrianMultilingualNeural", fallback["used"])
        self.assertIn("ru-RU-DmitryNeural", fallback["reason"])
        self.assertIn("en-US-AndrewMultilingualNeural", fallback["reason"])
        self.assertEqual("en-US-BrianMultilingualNeural", calls[-1][0])

    def test_all_edge_voices_failing_falls_back_to_macos_last_resort(self) -> None:
        def handler(voice: str, _text: str, _path: Path, _calls: list) -> None:
            raise ConnectionClosedBeforeAudio(f"{voice} refused")

        module, calls = _make_fake_edge(handler)
        macos_calls: list[str] = []
        out = self.root / "macos.wav"
        with self._patched_audio_pipeline(module, macos_calls):
            _, warnings = nv.make_scene_audio(
                self._scene("s-last"), out, tts="edge", voice="ru-RU-DmitryNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0,
            )

        self.assertEqual([nv.MACOS_FALLBACK_VOICE], macos_calls)
        tried_voices = {voice for voice, _ in calls}
        self.assertEqual(
            {"ru-RU-DmitryNeural", "en-US-AndrewMultilingualNeural", "en-US-BrianMultilingualNeural"},
            tried_voices,
        )
        [fallback] = nv.voice_fallbacks(warnings)
        self.assertEqual("edge ru-RU-DmitryNeural", fallback["requested"])
        self.assertEqual(f"macos {nv.MACOS_FALLBACK_VOICE}", fallback["used"])

    def test_per_voice_health_isolation_does_not_penalize_backup_voice(self) -> None:
        andrew_attempts = 0

        def handler(voice: str, text: str, path: Path, _calls: list) -> None:
            nonlocal andrew_attempts
            if voice == "ru-RU-DmitryNeural":
                raise ConnectionClosedBeforeAudio("close code 1006")
            if voice == "en-US-AndrewMultilingualNeural":
                andrew_attempts += 1
                if andrew_attempts == 1:
                    raise RuntimeError("transient single hiccup")
                path.write_bytes(f"edge:{voice}".encode("utf-8"))
                return
            raise AssertionError(f"unexpected voice {voice}")

        module, _calls = _make_fake_edge(handler)
        health: dict[str, object] = {}
        out = self.root / "isolated.wav"
        with self._patched_audio_pipeline(module):
            _, warnings = nv.make_scene_audio(
                self._scene("s-iso"), out, tts="edge", voice="ru-RU-DmitryNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0, voice_health=health,
            )

        # Andrew still got its full retry budget (succeeded on attempt 2) despite Dmitry failing first.
        self.assertEqual(2, andrew_attempts)
        self.assertIn("edge:ru-RU-DmitryNeural", health)
        self.assertNotIn("edge:en-US-AndrewMultilingualNeural", health)
        self.assertNotIn("edge", health)
        [fallback] = nv.voice_fallbacks(warnings)
        self.assertEqual("edge en-US-AndrewMultilingualNeural", fallback["used"])

    def test_circuit_breaker_skips_broken_dmitry_from_scene_three_onward(self) -> None:
        def handler(voice: str, text: str, path: Path, _calls: list) -> None:
            if voice == "ru-RU-DmitryNeural":
                raise ConnectionClosedBeforeAudio("close code 1006, received turn.start, response")
            path.write_bytes(f"edge:{voice}:{text}".encode("utf-8"))

        module, calls = _make_fake_edge(handler)
        health: dict[str, object] = {}
        per_scene_dmitry: list[int] = []
        per_scene_fallbacks: list[dict[str, str]] = []

        with self._patched_audio_pipeline(module):
            for idx in range(1, 6):
                before = sum(1 for voice, _ in calls if voice == "ru-RU-DmitryNeural")
                _, warnings = nv.make_scene_audio(
                    self._scene(f"s{idx}"),
                    self.root / f"s{idx}.wav",
                    tts="edge",
                    voice="ru-RU-DmitryNeural",
                    rate=175,
                    approval=None,
                    max_usd=None,
                    tempo=1.0,
                    voice_health=health,
                )
                after = sum(1 for voice, _ in calls if voice == "ru-RU-DmitryNeural")
                per_scene_dmitry.append(after - before)
                [fallback] = nv.voice_fallbacks(warnings)
                per_scene_fallbacks.append(fallback)

        # Scene 1: full EDGE_TTS_ATTEMPTS (3); Scene 2: single probe (1); Scenes 3-5: 0 network calls!
        self.assertEqual([nv.EDGE_TTS_ATTEMPTS, 1, 0, 0, 0], per_scene_dmitry)
        andrew_calls = sum(1 for voice, _ in calls if voice == "en-US-AndrewMultilingualNeural")
        self.assertEqual(5, andrew_calls)
        for idx, fallback in enumerate(per_scene_fallbacks, start=1):
            self.assertEqual(f"s{idx}", fallback["scene"])
            self.assertEqual("edge ru-RU-DmitryNeural", fallback["requested"])
            self.assertEqual("edge en-US-AndrewMultilingualNeural", fallback["used"])
            self.assertIn("close code 1006", fallback["reason"])
        self.assertIn("skipped after 2 failed scenes", per_scene_fallbacks[2]["reason"])

    def test_dmitry_recovery_on_scene_two_clears_health_and_restores_full_retries(self) -> None:
        scene_index = 0
        s3_dmitry_attempts = 0

        def handler(voice: str, text: str, path: Path, _calls: list) -> None:
            nonlocal s3_dmitry_attempts
            if voice == "ru-RU-DmitryNeural":
                if scene_index == 1:
                    raise ConnectionClosedBeforeAudio("temporary 1006")
                if scene_index == 3:
                    s3_dmitry_attempts += 1
                    if s3_dmitry_attempts == 1:
                        raise RuntimeError("transient glitch")
                path.write_bytes(b"edge:dmitry")
                return
            path.write_bytes(f"edge:{voice}".encode("utf-8"))

        module, calls = _make_fake_edge(handler)
        health: dict[str, object] = {}
        with self._patched_audio_pipeline(module):
            scene_index = 1
            _, w1 = nv.make_scene_audio(
                self._scene("s1"), self.root / "r1.wav", tts="edge", voice="ru-RU-DmitryNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0, voice_health=health,
            )
            self.assertIn("edge:ru-RU-DmitryNeural", health)
            self.assertEqual(1, len(nv.voice_fallbacks(w1)))

            scene_index = 2
            _, w2 = nv.make_scene_audio(
                self._scene("s2"), self.root / "r2.wav", tts="edge", voice="ru-RU-DmitryNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0, voice_health=health,
            )
            self.assertNotIn("edge:ru-RU-DmitryNeural", health)
            self.assertEqual([], nv.voice_fallbacks(w2))

            scene_index = 3
            _, w3 = nv.make_scene_audio(
                self._scene("s3"), self.root / "r3.wav", tts="edge", voice="ru-RU-DmitryNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0, voice_health=health,
            )
            self.assertEqual(2, s3_dmitry_attempts)
            self.assertEqual([], nv.voice_fallbacks(w3))

        # Andrew was only used on scene 1, never on scenes 2 or 3.
        self.assertEqual(1, sum(1 for voice, _ in calls if voice == "en-US-AndrewMultilingualNeural"))

    def test_healthy_dmitry_never_calls_fallback_or_emits_warnings(self) -> None:
        def handler(voice: str, text: str, path: Path, _calls: list) -> None:
            path.write_bytes(f"edge:{voice}".encode("utf-8"))

        module, calls = _make_fake_edge(handler)
        health: dict[str, object] = {}
        out = self.root / "ok.wav"
        with self._patched_audio_pipeline(module):
            _, warnings = nv.make_scene_audio(
                self._scene(), out, tts="edge", voice="ru-RU-DmitryNeural",
                rate=175, approval=None, max_usd=None, tempo=1.0, voice_health=health,
            )

        self.assertEqual([("ru-RU-DmitryNeural", self._scene()["narration"])], calls)
        self.assertEqual([], warnings)
        self.assertEqual({}, health)

    def test_degradation_notice_formats_edge_to_edge_fallback_in_russian(self) -> None:
        warnings = [
            nv._voice_fallback_warning(
                f"s{i}",
                "edge ru-RU-DmitryNeural",
                "edge en-US-AndrewMultilingualNeural",
                "edge ru-RU-DmitryNeural: edge-tts synthesis failed after 3 attempts: close code 1006",
            )
            for i in range(1, 9)
        ]
        meta = {
            "episode_id": "bamberg-news-2026-12-07-evening",
            "scene_count": 10,
            "warnings": warnings,
            "voice_fallbacks": nv.voice_fallbacks(warnings),
        }
        notice = nv.voice_degradation_notice(meta)
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertTrue(notice.startswith("⚠️ Озвучка частично запасным голосом:"))
        self.assertIn("8 из 10 сцен", notice)
        self.assertIn(
            "Microsoft (edge) en-US-AndrewMultilingualNeural вместо Microsoft (edge) ru-RU-DmitryNeural",
            notice,
        )
        self.assertIn("close code 1006", notice)


if __name__ == "__main__":
    unittest.main()
