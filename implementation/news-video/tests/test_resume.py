from __future__ import annotations
import json, os, shutil, signal, subprocess, tempfile, time, unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from lib import news_video as nv

class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.run = self.root / 'run'
        self.episode = nv.make_demo_episode('daily', compact=True)
        self.episode['scenes'] = self.episode['scenes'][:3]
        self.input = self.root / 'episode.json'; self.input.write_text(json.dumps(self.episode), encoding='utf-8')
        self.wav = self.root / 'fixture.wav'; self.mp4 = self.root / 'fixture.mp4'
        subprocess.run([nv.FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1', '-ar', '48000', str(self.wav)], check=True)
        subprocess.run([nv.FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:r=10:d=1', '-i', str(self.wav), '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-t', '1', str(self.mp4)], check=True)
        self.log = self.root / 'calls'; self.stop = self.root / 'stop'
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(nv, 'validate_episode', return_value=[]))
        self.stack.enter_context(mock.patch.object(nv, '_video_asset_for_scene', return_value=None))
        self.stack.enter_context(mock.patch.object(nv, '_ensure_motion_loop', side_effect=nv.RenderError('stub')))
        self.stack.enter_context(mock.patch.object(nv, 'create_scene_card'))
        def audio(scene, out, **kwargs):
            with self.log.open('a') as f: f.write('audio ' + scene['id'] + '\n')
            shutil.copyfile(self.wav, out); return 1.0, []
        def render(card, audio_path, out, **kwargs):
            scene_id = out.parent.name.rsplit('-', 1)[0]
            with self.log.open('a') as f: f.write('video ' + scene_id + '\n')
            if self.stop.exists() and scene_id == self.episode['scenes'][2]['id']:
                (self.root / 'blocked').touch(); time.sleep(60)
            shutil.copyfile(self.mp4, out)
        self.stack.enter_context(mock.patch.object(nv, 'make_scene_audio', side_effect=audio))
        self.stack.enter_context(mock.patch.object(nv, '_render_static_scene', side_effect=render))

    def render(self, **kwargs):
        return nv.render_episode(self.input, output_dir=self.run, tts='none', **kwargs)

    def test_killed_process_corruption_missing_audio_and_resume(self):
        self.stop.touch(); pid = os.fork()
        if pid == 0:
            try: self.render()
            finally: os._exit(0)
        try:
            deadline = time.monotonic() + 20
            while not (self.root / 'blocked').exists() and time.monotonic() < deadline: time.sleep(0.05)
            self.assertTrue((self.root / 'blocked').exists())
        finally:
            os.kill(pid, signal.SIGKILL); os.waitpid(pid, 0)
        self.assertFalse((self.run / 'SUCCESS').exists())
        checkpoint = json.loads((self.run / 'render/resume.json').read_text())
        ids = [s['id'] for s in self.episode['scenes']]
        good = self.run / checkpoint['scenes'][ids[0]]['video']; before = (good.read_bytes(), good.stat().st_mtime_ns)
        bad = self.run / checkpoint['scenes'][ids[1]]['video']; bad.write_bytes(b'broken mp4 without moov')
        missing = self.run / checkpoint['scenes'][ids[2]]['audio']; missing.unlink(); self.stop.unlink()
        self.render()
        self.assertEqual(before, (good.read_bytes(), good.stat().st_mtime_ns))
        self.assertEqual(b'broken mp4 without moov', bad.read_bytes())
        calls = self.log.read_text().splitlines()
        self.assertEqual(1, calls.count('video ' + ids[0])); self.assertEqual(2, calls.count('video ' + ids[1]))
        self.assertEqual(1, calls.count('audio ' + ids[1])); self.assertEqual(2, calls.count('audio ' + ids[2]))
        self.assertTrue((self.run / 'SUCCESS').is_file())

    def test_degraded_voice_is_recorded_and_reported_once(self):
        calls = self.root / 'notices'
        notifier = self.root / 'notify'
        notifier.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n'); notifier.chmod(0o755)
        def audio(scene, out, **kwargs):
            shutil.copyfile(self.wav, out)
            return 1.0, [nv._voice_fallback_warning(scene['id'], 'openai cedar', 'macos Milena', 'HTTP 503')]
        with mock.patch.object(nv, 'make_scene_audio', side_effect=audio), mock.patch.object(nv, 'OWNER_NOTIFY', notifier):
            result = self.render()
            again = self.render()
        self.assertEqual(3, len(result['voice_fallbacks']))
        self.assertEqual('sent', result['voice_notice'])
        self.assertEqual(result['sha256'], again['sha256'])
        [line] = calls.read_text().splitlines()
        self.assertIn('3 из 3 сцен', line)
        self.assertEqual(3, json.loads((self.run / 'run.json').read_text())['scene_count'])

    def test_changed_parameters_and_false_success(self):
        with mock.patch.object(nv, '_concat_scenes', side_effect=nv.RenderError('interrupted')):
            with self.assertRaises(nv.RenderError): self.render()
        self.assertFalse((self.run / 'SUCCESS').exists())
        with self.assertRaisesRegex(nv.RenderError, 'parameters changed'): self.render(rate=180)
        silent = self.root / 'video-only.mp4'
        subprocess.run([nv.FFMPEG, '-v', 'error', '-i', str(self.mp4), '-an', '-c:v', 'copy', str(silent)], check=True)
        with mock.patch.object(nv, '_concat_scenes', side_effect=lambda paths, out: shutil.copyfile(silent, out)):
            with self.assertRaisesRegex(nv.RenderError, 'failed validation'): self.render()
        self.assertFalse((self.run / 'SUCCESS').exists())

    def test_checksum_and_media_validation_guard_completed_run(self):
        self.render()
        checksum = self.run / 'render/episode.sha256'
        checksum.write_text('wrong checksum\n')
        with self.assertRaisesRegex(nv.RenderError, 'checksum'):
            self.render()
        corrupt = self.root / 'broken.mp4'
        corrupt.write_bytes(b'moov atom not found')
        self.assertFalse(nv._media_valid(corrupt, {'video', 'audio'}, nv._file_sha256(corrupt)))
        self.assertFalse(nv._media_valid(self.wav, {'audio', 'video'}))

    def test_missing_narration_is_not_success(self):
        def silent(scene, out, **kwargs):
            shutil.copyfile(self.wav, out)
            return 1.0, ['scene failed, used caption-only fallback']
        with mock.patch.object(nv, 'make_scene_audio', side_effect=silent):
            with self.assertRaisesRegex(nv.RenderError, 'narration unavailable'):
                nv.render_episode(self.input, output_dir=self.run, tts='macos')
        self.assertFalse((self.run / 'SUCCESS').exists())

    def test_command_waits_and_reports_failure(self):
        start = time.monotonic()
        with self.assertRaises(nv.RenderError): nv._run(['/bin/sh', '-c', 'sleep 0.3; exit 7'], timeout=3)
        self.assertGreaterEqual(time.monotonic() - start, 0.25)
        with self.assertRaisesRegex(nv.RenderError, 'timed out'): nv._run(['/bin/sleep', '5'], timeout=1)

class NarrationAudioTests(unittest.TestCase):
    def test_silence_is_rejected_but_signal_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            silence = Path(directory) / 'silence.wav'
            tone = Path(directory) / 'tone.wav'
            nv._silence(silence, 1)
            nv._run([nv.FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
                     'sine=frequency=440:duration=1', str(tone)])
            with self.assertRaises(nv.RenderError):
                nv._require_audible_audio(silence)
            nv._require_audible_audio(tone)

    def test_failed_synthesis_aborts(self):
        with mock.patch.object(nv, '_tts_macos', side_effect=nv.RenderError('failed')):
            with self.assertRaisesRegex(nv.RenderError, 'narration unavailable'):
                nv.make_scene_audio({'id': 'test', 'narration': 'Тест'}, Path('/tmp/unused.wav'),
                                    tts='macos', voice='Milena', rate=175, approval=None, max_usd=None)

    def test_openai_failure_without_any_backup_voice_aborts(self):
        # Owner 2026-12-03: a failing voice degrades to a backup voice (tests/test_voice.py);
        # only when every voice in the chain fails is the scene refused.
        with mock.patch.object(nv, '_tts_openai', side_effect=nv.RenderError('offline')), \
             mock.patch.object(nv, '_tts_macos', side_effect=nv.RenderError('say failed')), \
             mock.patch.object(nv, '_tts_edge', side_effect=nv.RenderError('403')):
            with self.assertRaisesRegex(nv.RenderError, 'narration unavailable'):
                nv.make_scene_audio({'id': 'test', 'narration': 'Тест'}, Path('/tmp/unused.wav'),
                                    tts='openai', voice='cedar', rate=175, approval='test', max_usd=1)
