"""BUG-034 / REQ-001: Tests for the assertion-guarded Bamberg News fork patch
``implementation/bamberg-news/patches/edge_voice_fallback.py`` AND the unified
tracked renderer ``implementation/news-video/lib/news_video.py`` configured with
``implementation/bamberg-news/edition.json``.

All tests are self-contained and run everywhere (including clean CI runners
without ``~/.openclaw/``) with zero skips.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


PATCH_FILE = Path(__file__).resolve().parents[1] / "patches" / "edge_voice_fallback.py"
_spec = importlib.util.spec_from_file_location("bamberg_edge_voice_fallback_patch", PATCH_FILE)
assert _spec is not None and _spec.loader is not None
patch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(patch)


class ConnectionClosedBeforeAudio(RuntimeError):
    """Stand-in for the WebSocket 1006 error raised by edge-tts 7.4.2 on ru-RU voices."""


def _synthetic_source() -> str:
    hunk_consts, hunk_make, hunk_chain, hunk_health = (pair[0] for pair in patch.HUNKS)
    return (
        "from __future__ import annotations\n"
        "from pathlib import Path\n"
        "from typing import Any\n"
        "TTS_TEMPO = 1.0\n"
        "class RenderError(RuntimeError): pass\n"
        "class PaidAPIApprovalRequired(RuntimeError): pass\n"
        + hunk_consts
        + "def _tts_edge(*args, **kwargs): pass\n"
        + "def _tts_openai(*args, **kwargs): pass\n"
        + "def _tts_macos(*args, **kwargs): pass\n"
        + "def _require_audible_audio(path): pass\n"
        + "def _silence(path, seconds): pass\n"
        + "def _duration(path): return 1.0\n"
        + "def estimate_narration_seconds(text): return 2.0\n"
        + "def _short_reason(exc): return str(exc)\n"
        + "def _voice_fallback_warning(sid, req, used, reason): return f'{sid}:{req}->{used}:{reason}'\n"
        + "def voice_degradation_notice(meta): return None\n"
        + hunk_make
        + hunk_chain
        + "def render_episode():\n"
        + "    if True:\n"
        + hunk_health
        + "        return voice_health\n"
    )


def _load_module_from_path(module_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


class EdgeVoiceFallbackPatchTests(unittest.TestCase):
    """Synthetic tests for the patch script itself; need nothing installed."""

    SOURCE = _synthetic_source()

    def test_patch_compiles_and_is_idempotent(self) -> None:
        self.assertEqual("needed", patch.state(self.SOURCE))
        once = patch.apply_patch(self.SOURCE)
        compile(once, "news_video.py", "exec")
        self.assertEqual("patched", patch.state(once))
        self.assertEqual(once, patch.apply_patch(once))

    def test_revert_restores_original_text(self) -> None:
        patched = patch.apply_patch(self.SOURCE)
        reverted = patch.revert(patched)
        self.assertEqual(self.SOURCE, reverted)
        self.assertEqual("needed", patch.state(reverted))
        # Reverting already-unpatched text is a no-op.
        self.assertEqual(self.SOURCE, patch.revert(self.SOURCE))

    def test_changed_shape_is_refused_and_nothing_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "news_video.py"
            changed = self.SOURCE.replace('EDGE_TTS_ATTEMPTS = 3', 'EDGE_TTS_ATTEMPTS = 5')
            target.write_text(changed, encoding="utf-8")
            with self.assertRaises(patch.UnexpectedShape):
                patch.write_patched(target)
            self.assertEqual(changed, target.read_text(encoding="utf-8"))
            self.assertEqual(["news_video.py"], [p.name for p in Path(folder).iterdir()])
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(2, patch.main(["--target", str(target), "--apply"]))

    def test_partly_patched_file_is_refused(self) -> None:
        half = self.SOURCE.replace(patch.HUNKS[0][0], patch.HUNKS[0][1])
        with self.assertRaises(patch.UnexpectedShape):
            patch.state(half)
        with self.assertRaises(patch.UnexpectedShape):
            patch.apply_patch(half)

    def test_missing_required_marker_is_refused(self) -> None:
        broken = self.SOURCE.replace("def voice_degradation_notice(", "def other_notice(")
        with self.assertRaises(patch.UnexpectedShape):
            patch.state(broken)

    def test_apply_keeps_pristine_backup_and_never_overwrites_one(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "news_video.py"
            target.write_text(self.SOURCE, encoding="utf-8")
            target.chmod(0o640)
            stamp = dt.date(2026, 12, 7)
            backup = patch.write_patched(target, today=stamp)
            self.assertIsNotNone(backup)
            assert backup is not None
            self.assertEqual("news_video.py.bak-bug034-2026-12-07", backup.name)
            self.assertEqual(self.SOURCE, backup.read_text(encoding="utf-8"))
            self.assertEqual("patched", patch.state(target.read_text(encoding="utf-8")))
            self.assertEqual(0o640, target.stat().st_mode & 0o777)
            # Idempotent: already patched returns None.
            self.assertIsNone(patch.write_patched(target, today=stamp))
            # Refuses to overwrite an existing same-day backup.
            target.write_text(self.SOURCE, encoding="utf-8")
            with self.assertRaises(patch.UnexpectedShape):
                patch.write_patched(target, today=stamp)
            self.assertEqual(self.SOURCE, target.read_text(encoding="utf-8"))

    def test_cli_exit_codes_and_read_only_default(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "news_video.py"
            target.write_text(self.SOURCE, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(1, patch.main(["--target", str(target)]))
            # Read-only check did not modify the file or create a backup.
            self.assertEqual(self.SOURCE, target.read_text(encoding="utf-8"))
            self.assertEqual(["news_video.py"], [p.name for p in Path(folder).iterdir()])

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, patch.main(["--target", str(target), "--apply"]))
            self.assertEqual("patched", patch.state(target.read_text(encoding="utf-8")))

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, patch.main(["--target", str(target)]))

            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(2, patch.main(["--target", str(Path(folder) / "missing.py")]))


class UnifiedBambergRendererVoiceFallbackTests(unittest.TestCase):
    """Tests against the tracked unified news_video.py + Bamberg edition.json (0 skips in CI)."""

    BAMBERG_ROOT = Path(__file__).resolve().parents[1]
    EDITION_PATH = BAMBERG_ROOT / "edition.json"
    UNIFIED_RENDERER = BAMBERG_ROOT.parent / "news-video" / "lib" / "news_video.py"

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.addCleanup(sys.modules.pop, "bamberg_unified_nv_test", None)
        self.nv = _load_module_from_path("bamberg_unified_nv_test", self.UNIFIED_RENDERER)
        self.edition = self.nv.load_edition_settings(self.EDITION_PATH)

    def _run_dmitry_1006_render(self, *, scenes: int = 4):
        nv_mod = self.nv
        calls: list[tuple[str, str]] = []
        macos_calls: list[str] = []

        class Communicate:
            def __init__(self, text: str, voice: str, rate: str = "+0%"):
                self.text = text
                self.voice = voice

            async def save(self, path: str) -> None:
                calls.append((self.voice, self.text))
                if self.voice == "ru-RU-DmitryNeural":
                    raise ConnectionClosedBeforeAudio("close code 1006, received turn.start, response")
                Path(path).write_bytes(f"edge:{self.voice}".encode("utf-8"))

        fake_edge = types.SimpleNamespace(Communicate=Communicate)

        def fake_convert(src: Path, dst: Path, *, tempo: float = nv_mod.TTS_TEMPO) -> None:
            shutil.copyfile(src, dst)

        def fake_concat(parts: list[Path], out_path: Path) -> None:
            out_path.write_bytes(b"".join(p.read_bytes() for p in parts))

        def fake_macos(text: str, out_path: Path, *, voice: str, rate: int, tempo: float = nv_mod.TTS_TEMPO) -> None:
            macos_calls.append(voice)
            out_path.write_bytes(f"macos:{voice}".encode("utf-8"))

        health: dict[str, object] = {}
        per_scene_dmitry: list[int] = []
        warnings_all: list[str] = []
        out_dir = self.root / "out-unified"
        out_dir.mkdir(parents=True, exist_ok=True)
        default_voice = self.edition["tts"]["default_voice"]
        default_tempo = float(self.edition["tts"]["tempo"])
        default_rate = int(self.edition["tts"]["rate"])

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(sys.modules, {"edge_tts": fake_edge}))
            stack.enter_context(mock.patch.object(nv_mod, "EDGE_TTS_RETRY_SECONDS", 0))
            stack.enter_context(mock.patch.object(nv_mod, "_duration", return_value=2.5))
            stack.enter_context(mock.patch.object(nv_mod, "_convert_audio", side_effect=fake_convert))
            stack.enter_context(mock.patch.object(nv_mod, "_write_audio_concat", side_effect=fake_concat))
            stack.enter_context(mock.patch.object(nv_mod, "_require_audible_audio", return_value=None))
            stack.enter_context(mock.patch.object(nv_mod, "_tts_macos", side_effect=fake_macos))

            for idx in range(1, scenes + 1):
                before = sum(1 for voice, _ in calls if voice == default_voice)
                scene = {
                    "id": f"s{idx}",
                    "narration": "В Бамберге городской совет одобрил обновлённый план благоустройства набережной.",
                    "duration_hint": 2.0,
                }
                _, scene_warnings = nv_mod.make_scene_audio(
                    scene,
                    out_dir / f"s{idx}.wav",
                    tts=self.edition["tts"]["default_provider"],
                    voice=default_voice,
                    rate=default_rate,
                    approval=None,
                    max_usd=None,
                    tempo=default_tempo,
                    voice_health=health,
                )
                after = sum(1 for voice, _ in calls if voice == default_voice)
                per_scene_dmitry.append(after - before)
                warnings_all.extend(scene_warnings)

        return calls, macos_calls, per_scene_dmitry, warnings_all, health

    def test_unified_renderer_with_bamberg_edition_uses_andrew_circuit_breaks_and_notifies(self) -> None:
        nv_mod = self.nv
        self.assertEqual("bamberg-news", self.edition["edition_id"])
        self.assertEqual("edge", self.edition["tts"]["default_provider"])
        self.assertEqual("ru-RU-DmitryNeural", self.edition["tts"]["default_voice"])
        self.assertEqual(1.0, self.edition["tts"]["tempo"])

        self.assertEqual(
            [
                ("edge", "ru-RU-DmitryNeural"),
                ("edge", "en-US-AndrewMultilingualNeural"),
                ("edge", "en-US-BrianMultilingualNeural"),
                ("macos", nv_mod.MACOS_FALLBACK_VOICE),
            ],
            nv_mod._voice_chain("edge", self.edition["tts"]["default_voice"], True),
        )

        calls, macos_calls, per_scene_dmitry, warnings, health = self._run_dmitry_1006_render(scenes=4)
        self.assertEqual([], macos_calls)
        self.assertEqual([nv_mod.EDGE_TTS_ATTEMPTS, 1, 0, 0], per_scene_dmitry)
        self.assertEqual(4, sum(1 for voice, _ in calls if voice == "en-US-AndrewMultilingualNeural"))
        self.assertIn("edge:ru-RU-DmitryNeural", health)
        self.assertNotIn("edge:en-US-AndrewMultilingualNeural", health)

        fallbacks = nv_mod.voice_fallbacks(warnings)
        self.assertEqual(4, len(fallbacks))
        for fb in fallbacks:
            self.assertEqual("edge ru-RU-DmitryNeural", fb["requested"])
            self.assertEqual("edge en-US-AndrewMultilingualNeural", fb["used"])

        meta = {
            "episode_id": "bamberg-news-2026-12-08-evening",
            "profile": "daily",
            "scene_count": 4,
            "warnings": warnings,
            "voice_fallbacks": fallbacks,
        }
        notice = nv_mod.voice_degradation_notice(meta, edition_settings=self.edition)
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertIn("4 из 4 сцен", notice)
        self.assertIn("Microsoft (edge) en-US-AndrewMultilingualNeural вместо Microsoft (edge) ru-RU-DmitryNeural", notice)

        # Owner degradation notice uses [Bamberg News] from edition.json and sends once.
        run_dir = self.root / "bamberg-run"
        (run_dir / "render").mkdir(parents=True)
        calls_log = self.root / "notify.log"
        notifier = self.root / "notify"
        notifier.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls_log}"\n', encoding="utf-8")
        notifier.chmod(0o755)
        with mock.patch.object(nv_mod, "OWNER_NOTIFY", notifier):
            self.assertEqual("sent", nv_mod.notify_voice_degradation(run_dir, meta, edition_settings=self.edition))
            self.assertEqual("already-sent", nv_mod.notify_voice_degradation(run_dir, meta, edition_settings=self.edition))
        [line] = calls_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(line.startswith("[Bamberg News] bamberg-news-2026-12-08-evening: ⚠️"), line)
        self.assertIn("4 из 4 сцен", line)

    def test_unified_renderer_authorizes_bamberg_edge_export_under_bamberg_persona(self) -> None:
        nv_mod = self.nv
        recorded: list[dict[str, object]] = []

        class FakeClient:
            def execute(self, kind, persona, target, params, key, principal=None, timeout=60):
                recorded.append({"kind": kind, "persona": persona, "principal": principal, "key": key})
                return {"id": "op-1", "state": "succeeded"}

        fake_core = mock.Mock()
        fake_core.switched.side_effect = lambda name: name == "exports"
        fake_core.Client.side_effect = FakeClient

        episode = {
            "episode_id": "bamberg-news-2026-12-08-morning",
            "profile": "daily",
            "scenes": [{"id": "s1", "narration": "Доброе утро, Бамберг."}],
        }
        with mock.patch.object(nv_mod, "_core_client", return_value=fake_core):
            result = nv_mod.authorize_narration_export(
                "edge",
                self.edition["tts"]["default_voice"],
                episode,
                edition_settings=self.edition,
            )
        self.assertEqual(("edge", "ru-RU-DmitryNeural", True, []), result)
        self.assertEqual(
            [{"kind": "export.narration.edge", "persona": "bamberg-news", "principal": "agent:bamberg-news",
              "key": "narration:bamberg-news-2026-12-08-morning:edge"}],
            recorded,
        )


if __name__ == "__main__":
    unittest.main()
