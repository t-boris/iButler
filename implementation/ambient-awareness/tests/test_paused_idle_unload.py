"""BUG-042: Idle unloading of speech and local model workers while observation is paused."""
from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from butler_ambient.analysis import DEFAULT_DIALOGUE_MODEL, LocalAnalyzer
from butler_ambient.conversation import Conversation, DEFAULT_PAUSED_IDLE_UNLOAD_SECONDS
from butler_ambient.dictation import Dictation
from butler_ambient.listening import Listening
from butler_ambient.service import Service
from butler_ambient.store import Store
from butler_ambient.transcriber import ResidentWhisper


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class FakeWorkerProcess:
    def __init__(self, *, timeout_on_communicate=False):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()
        self.terminated = False
        self.killed = False
        self.returncode = None
        self.timeout_on_communicate = timeout_on_communicate

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self.timeout_on_communicate:
            self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.timeout_on_communicate and not self.killed:
            from butler_ambient import processes as subprocess
            raise subprocess.TimeoutExpired("fake-worker", timeout or 3)
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def communicate(self, timeout=None):
        self.wait(timeout=timeout)
        return b"", b""


class FakeTranscriber:
    def __init__(self, *, available=True):
        self.available = available
        self.executable = Path("/usr/local/bin/whisper-server")
        self.process = None
        self.operations = {}
        self._in_flight = 0
        self.warm_calls = 0
        self.unload_calls = 0

    def warm(self):
        self.warm_calls += 1
        if self.process is None or self.process.poll() is not None:
            self.process = FakeWorkerProcess()

    def unload(self):
        self.unload_calls += 1
        if self.operations or self._in_flight > 0:
            return False
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
        self.process = None
        return True

    def stop(self):
        self.unload()

    def client(self):
        return SimpleNamespace(transcribe=self.transcribe, cancel=lambda: None)

    def transcribe(self, data, token=None):
        self.warm()
        return "продиктованный текст"


class FakeAnalyzer:
    def __init__(self, model=DEFAULT_DIALOGUE_MODEL, *, port=11435):
        self.model = model
        self.port = port
        self.operations = set()
        self.warm_calls = 0
        self.unload_calls = 0
        self.transcriber = None

    def warm(self):
        self.warm_calls += 1

    def unload(self):
        if self.operations:
            return False
        self.unload_calls += 1
        return True

    def cancel(self):
        pass

    def transcribe(self, data, token=None):
        if self.transcriber is not None:
            return self.transcriber.transcribe(data, token)
        return ""


class ResidentWhisperUnloadTests(unittest.TestCase):
    def test_unload_terminates_process_without_ending_so_future_warm_succeeds(self):
        worker = ResidentWhisper("synthetic.bin")
        proc = FakeWorkerProcess()
        worker.process = proc
        worker.port = 19999

        self.assertTrue(worker.unload())
        self.assertTrue(proc.terminated)
        self.assertIsNone(worker.process)
        self.assertIsNone(worker.port)
        self.assertFalse(worker.ended.is_set())

        # Unlike stop(), a subsequent warm() does not raise "ASR stopped" and launches a fresh server.
        new_proc = FakeWorkerProcess()
        mock_conn = Mock()
        mock_response = mock_conn.getresponse.return_value
        mock_response.status = 200
        mock_response.read.return_value = b'{"status":"ok"}'
        with patch("butler_ambient.transcriber.subprocess.Popen", return_value=new_proc) as popen, \
             patch("butler_ambient.transcriber.http.client.HTTPConnection", return_value=mock_conn):
            worker.warm()
        popen.assert_called_once()
        self.assertIs(worker.process, new_proc)
        self.assertIsNotNone(worker.port)

        # Contrast with stop(), which permanently ends the worker.
        worker.stop()
        self.assertTrue(worker.ended.is_set())
        with self.assertRaises(RuntimeError):
            worker.warm()

    def test_unload_kills_unresponsive_process_after_timeout(self):
        worker = ResidentWhisper("synthetic.bin")
        proc = FakeWorkerProcess(timeout_on_communicate=True)
        worker.process = proc
        worker.port = 19998

        self.assertTrue(worker.unload())
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        self.assertIsNone(worker.process)
        self.assertIsNone(worker.port)

    def test_unload_skips_while_transcription_is_in_flight(self):
        admitted = threading.Event()
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                admitted.set()
                release.wait(3)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"text":"synthetic"}')

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        worker = ResidentWhisper("synthetic.bin")
        proc = FakeWorkerProcess()
        worker.process = proc
        worker.port = server.server_address[1]
        result = []

        def run():
            result.append(worker.transcribe(b"RIFFsynthetic"))

        thread = threading.Thread(target=run)
        try:
            thread.start()
            self.assertTrue(admitted.wait(2))
            self.assertFalse(worker.unload())
            self.assertFalse(proc.terminated)
            self.assertIs(worker.process, proc)
            release.set()
            thread.join(2)
            self.assertEqual(result, ["synthetic"])
            # Now that transcription finished, unload succeeds cleanly.
            self.assertTrue(worker.unload())
            self.assertTrue(proc.terminated)
            self.assertIsNone(worker.process)
        finally:
            release.set()
            thread.join(3)
            worker.stop()
            server.shutdown()
            server.server_close()

    def test_transcribe_lazily_reloads_after_unload(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"text":"\xd0\xbf\xd1\x80\xd0\xb8\xd0\xb2\xd0\xb5\xd1\x82"}')

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        worker = ResidentWhisper("synthetic.bin")
        first_proc = FakeWorkerProcess()
        worker.process = first_proc
        worker.port = server.server_address[1]
        try:
            self.assertTrue(worker.unload())
            self.assertTrue(first_proc.terminated)
            self.assertIsNone(worker.process)

            restarted = FakeWorkerProcess()
            warm_calls = []

            def fake_warm():
                warm_calls.append(True)
                worker.process = restarted
                worker.port = server.server_address[1]

            with patch.object(worker, "warm", side_effect=fake_warm):
                text = worker.transcribe(b"RIFFsynthetic")
            self.assertEqual(text, "привет")
            self.assertEqual(len(warm_calls), 1)
            self.assertIs(worker.process, restarted)
        finally:
            worker.stop()
            server.shutdown()
            server.server_close()


class LocalAnalyzerUnloadTests(unittest.TestCase):
    def test_unload_sends_keep_alive_zero_on_dialogue_loopback_port_without_check_local(self):
        for dialogue, expected_port in ((True, 11435), (False, 11434)):
            with self.subTest(dialogue=dialogue):
                analyzer = LocalAnalyzer(DEFAULT_DIALOGUE_MODEL, dialogue=dialogue)
                self.assertEqual(analyzer.port, expected_port)
                conn = Mock()
                response = conn.getresponse.return_value
                response.status = 200
                response.read.return_value = b'{"done":true}'

                with patch.object(analyzer, "check_local", side_effect=AssertionError("must not call /api/show")), \
                     patch("butler_ambient.analysis.http.client.HTTPConnection", return_value=conn) as http_cls:
                    self.assertTrue(analyzer.unload())

                http_cls.assert_called_once_with("127.0.0.1", expected_port, timeout=10)
                method, path, body, headers = conn.request.call_args.args
                self.assertEqual((method, path), ("POST", "/api/generate"))
                payload = json.loads(body)
                self.assertEqual(payload, {"model": DEFAULT_DIALOGUE_MODEL, "prompt": "", "stream": False, "keep_alive": 0})
                self.assertEqual(headers, {"Content-Type": "application/json"})
                conn.close.assert_called_once()

    def test_unload_skips_when_operation_is_in_flight(self):
        analyzer = LocalAnalyzer(DEFAULT_DIALOGUE_MODEL, dialogue=True)
        analyzer.operations.add(object())
        with patch("butler_ambient.analysis.http.client.HTTPConnection") as http_cls:
            self.assertFalse(analyzer.unload())
        http_cls.assert_not_called()

    def test_unload_handles_unreachable_ollama_gracefully(self):
        analyzer = LocalAnalyzer(DEFAULT_DIALOGUE_MODEL, dialogue=True)
        conn = Mock()
        conn.request.side_effect = ConnectionRefusedError("ollama stopped")
        with patch("butler_ambient.analysis.http.client.HTTPConnection", return_value=conn):
            self.assertFalse(analyzer.unload())
        conn.close.assert_called_once()


class PausedIdleUnloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        self.now = 1_792_700_000.0
        self.inputs = Mock(audio_status={"ready": True, "echo_cancellation": True}, playback={"state": "idle", "id": None})

    def tearDown(self):
        if hasattr(self, "service"):
            self.service.stop()
        self.store.close()
        self.temp.cleanup()

    def make_service(self, *, enabled=True, voice_enabled=True, config=None):
        self.store.set("enabled", enabled)
        self.store.set("voice_enabled", voice_enabled)
        self.store.set("voice_profile", "baritone")
        fake_bin = Path(self.temp.name) / "bin"
        fake_bin.mkdir(exist_ok=True)
        fake_whisper_server = fake_bin / "whisper-server"
        fake_whisper_server.write_text("#!/bin/sh\nexit 0\n")
        fake_whisper_cli = fake_bin / "whisper-cli"
        fake_whisper_cli.write_text("#!/bin/sh\nexit 0\n")
        fake_model = Path(self.temp.name) / "ggml-test.bin"
        fake_model.write_bytes(b"fake")
        merged_config = {
            "whisper_cli": str(fake_whisper_cli),
            "whisper_model": str(fake_model),
            **(config or {}),
        }
        self.service = Service(self.store, self.inputs, Mock(), Mock(), config=merged_config,
                               clock=lambda: self.now, transport=Mock())
        self.voice = Conversation(self.service)
        self.service.voice = self.voice
        self.transcriber = FakeTranscriber(available=True)
        self.model = FakeAnalyzer(DEFAULT_DIALOGUE_MODEL, port=11435)
        self.vision_model = FakeAnalyzer("gemma3:4b", port=11434)
        self.voice.transcriber = self.transcriber
        self.voice.model = self.model
        self.voice.vision_model = self.vision_model
        self.model.transcriber = self.transcriber.client()
        self.service.listening = Listening(self.service)
        self.service.listening.model = self.model
        self.created_workers = []

        def fake_ensure_worker(_token):
            if self.voice.worker is None or self.voice.worker.poll() is not None:
                worker = FakeWorkerProcess()
                self.created_workers.append(worker)
                self.voice.worker = worker
            return self.voice.worker

        output_dir = self.store.root / "voice/output"
        output_dir.mkdir(parents=True, exist_ok=True)
        counter = [0]

        def fake_line(_process, _token, seconds=90):
            counter[0] += 1
            wav = output_dir / f"{counter[0]:032x}.wav"
            wav.write_bytes(b"RIFFsynthetic")
            return {"file": str(wav)}

        self.voice._ensure_worker = fake_ensure_worker
        self.voice._line = fake_line
        return self.voice

    def test_active_observation_keeps_workers_warm_indefinitely(self):
        voice = self.make_service(enabled=True, voice_enabled=True)
        voice._warm_step()
        self.assertEqual(self.transcriber.warm_calls, 1)
        self.assertEqual(self.model.warm_calls, 1)
        self.assertEqual(self.vision_model.warm_calls, 1)
        self.assertEqual(len(self.created_workers), 1)
        self.assertFalse(voice.workers_unloaded)
        self.assertFalse(voice.diagnostics()["workers_unloaded"])
        self.assertEqual(voice.readiness, {"asr": "ready", "model": "ready", "vision": "ready", "voice": "ready"})

        # Even after 10 hours while active, nothing is unloaded.
        self.now += 36_000
        voice._warm_step()
        self.assertEqual(self.transcriber.unload_calls, 0)
        self.assertEqual(self.model.unload_calls, 0)
        self.assertEqual(self.vision_model.unload_calls, 0)
        self.assertFalse(self.created_workers[0].terminated)
        self.assertFalse(voice.workers_unloaded)

    def test_voice_worker_is_not_spawned_when_voice_disabled_even_while_active(self):
        voice = self.make_service(enabled=True, voice_enabled=False)
        voice._warm_step()
        self.assertEqual(self.transcriber.warm_calls, 1)
        self.assertEqual(self.model.warm_calls, 1)
        self.assertEqual(self.vision_model.warm_calls, 1)
        self.assertEqual(len(self.created_workers), 0)
        self.assertIsNone(voice.worker)
        self.assertEqual(voice.readiness["voice"], "idle")

    def test_starting_already_paused_skips_initial_warm(self):
        voice = self.make_service(enabled=False, voice_enabled=True)
        self.assertTrue(voice.workers_unloaded)
        self.assertTrue(voice.diagnostics()["workers_unloaded"])
        voice._warm_step()
        self.assertEqual(self.transcriber.warm_calls, 0)
        self.assertEqual(self.model.warm_calls, 0)
        self.assertEqual(self.vision_model.warm_calls, 0)
        self.assertEqual(len(self.created_workers), 0)
        self.assertEqual(voice.readiness, {"asr": "idle", "model": "idle", "vision": "idle", "voice": "idle"})

    def test_pause_grace_period_then_unload_all_workers_and_stay_unloaded(self):
        voice = self.make_service(enabled=True, voice_enabled=True)
        voice._warm_step()
        worker = self.created_workers[0]
        self.assertFalse(worker.terminated)

        # Pause observation.
        self.service.control("enabled", {"value": False})
        self.assertEqual(voice.paused_since, self.now)

        # Before grace period elapses (29m 59s), everything stays warm.
        self.now += DEFAULT_PAUSED_IDLE_UNLOAD_SECONDS - 1
        voice._warm_step()
        self.assertEqual(self.transcriber.unload_calls, 0)
        self.assertEqual(self.model.unload_calls, 0)
        self.assertEqual(self.vision_model.unload_calls, 0)
        self.assertFalse(worker.terminated)
        self.assertFalse(voice.workers_unloaded)

        # Once grace period elapses (30m), all workers unload cleanly.
        self.now += 1
        voice._warm_step()
        self.assertEqual(self.transcriber.unload_calls, 1)
        self.assertEqual(self.model.unload_calls, 1)
        self.assertEqual(self.vision_model.unload_calls, 1)
        self.assertTrue(worker.terminated)
        self.assertIsNone(voice.worker)
        self.assertIsNone(voice.warmed_profile)
        self.assertTrue(voice.workers_unloaded)
        self.assertTrue(voice.diagnostics()["workers_unloaded"])
        self.assertEqual(voice.readiness, {"asr": "idle", "model": "idle", "vision": "idle", "voice": "idle"})

        # Subsequent 5-second ticks do NOT re-warm and do NOT repeat unload HTTP calls.
        warm_snapshot = (self.transcriber.warm_calls, self.model.warm_calls, self.vision_model.warm_calls, len(self.created_workers))
        for _ in range(5):
            self.now += 5
            voice._warm_step()
        self.assertEqual((self.transcriber.warm_calls, self.model.warm_calls, self.vision_model.warm_calls, len(self.created_workers)),
                         warm_snapshot)
        self.assertEqual(self.transcriber.unload_calls, 1)
        self.assertEqual(self.model.unload_calls, 1)
        self.assertEqual(self.vision_model.unload_calls, 1)

    def test_unload_skipped_while_dictation_or_turn_or_worker_busy(self):
        voice = self.make_service(enabled=True, voice_enabled=True, config={"paused_idle_unload_seconds": 60})
        voice._warm_step()
        worker = self.created_workers[0]
        self.service.control("enabled", {"value": False})
        self.now += 120

        # 1. Dictation listening blocks unload.
        self.service.dictation.state = "listening"
        voice._warm_step()
        self.assertFalse(voice.workers_unloaded)
        self.assertEqual(self.transcriber.unload_calls, 0)
        self.assertEqual(self.model.unload_calls, 0)
        self.assertFalse(worker.terminated)
        self.service.dictation.state = "idle"

        # 2. Active turn blocks unload.
        voice.turn_active = True
        voice._warm_step()
        self.assertFalse(voice.workers_unloaded)
        self.assertEqual(self.model.unload_calls, 0)
        voice.turn_active = False

        # 3. Busy voice worker blocks unload.
        voice.worker_busy = True
        voice._warm_step()
        self.assertFalse(voice.workers_unloaded)
        self.assertFalse(worker.terminated)
        voice.worker_busy = False

        # 4. In-flight model operation blocks unload.
        self.model.operations.add(object())
        voice._warm_step()
        self.assertFalse(voice.workers_unloaded)
        self.assertEqual(self.model.unload_calls, 0)
        self.model.operations.clear()

        # Once idle, unload runs cleanly.
        voice._warm_step()
        self.assertTrue(voice.workers_unloaded)
        self.assertEqual(self.transcriber.unload_calls, 1)
        self.assertEqual(self.model.unload_calls, 1)
        self.assertTrue(worker.terminated)

    def test_dictation_while_paused_reloads_asr_only_and_unloads_asr_again_after_idle(self):
        voice = self.make_service(enabled=True, voice_enabled=True, config={"paused_idle_unload_seconds": 60})
        voice._warm_step()
        self.service.control("enabled", {"value": False})
        self.now += 60
        voice._warm_step()
        self.assertTrue(voice.workers_unloaded)
        self.assertIsNone(self.transcriber.process)

        # Dictation is allowed even while workers are unloaded.
        self.assertIsNone(self.service.dictation.unavailable())
        capture = SimpleNamespace(start=Mock(), request_stop=Mock(), abort=Mock(), thread=None)
        self.service.dictation.capture_factory = lambda s, d: capture
        self.now += 10
        view = self.service.dictation.start()
        self.assertEqual(view["state"], "listening")
        self.assertEqual(voice.last_activity_at, self.now)

        # Recognition lazily reloads whisper-server only; Ollama and voice_worker stay unloaded.
        text = self.service.listening.model.transcribe(b"RIFFsynthetic")
        self.assertEqual(text, "продиктованный текст")
        self.assertIsNotNone(self.transcriber.process)
        self.assertEqual(self.transcriber.warm_calls, 2)
        self.assertEqual(self.model.warm_calls, 1)
        self.assertEqual(self.vision_model.warm_calls, 1)
        self.assertEqual(len(self.created_workers), 1)

        self.now += 5
        self.assertTrue(self.service.dictation.hear(text, session=capture))
        self.assertEqual(voice.last_activity_at, self.now)
        self.service.dictation.stop()
        self.service.dictation.session_finished(capture)
        self.assertEqual(self.service.dictation.state, "done")

        # Within grace period after dictation, ASR stays warm and Ollama/TTS stay unloaded.
        self.now += 30
        voice._warm_step()
        self.assertIsNotNone(self.transcriber.process)
        self.assertEqual(self.transcriber.unload_calls, 1)
        self.assertEqual(self.model.warm_calls, 1)
        self.assertEqual(len(self.created_workers), 1)

        # After idle threshold elapses again, ASR unloads without re-calling Ollama unload.
        self.now += 35
        voice._warm_step()
        self.assertIsNone(self.transcriber.process)
        self.assertEqual(self.transcriber.unload_calls, 2)
        self.assertEqual(self.model.unload_calls, 1)

    def test_resume_immediately_wakes_warm_thread_and_reloads_workers(self):
        voice = self.make_service(enabled=True, voice_enabled=True, config={"paused_idle_unload_seconds": 60})
        voice._warm_step()
        self.service.control("enabled", {"value": False})
        self.now += 60
        voice._warm_step()
        self.assertTrue(voice.workers_unloaded)
        self.assertIsNone(voice.worker)

        # Start the real _warm thread; it should stay unloaded while paused.
        voice.warm_thread = threading.Thread(target=voice._warm, daemon=True)
        voice.warm_thread.start()
        time.sleep(0.05)
        self.assertTrue(voice.workers_unloaded)
        self.assertEqual(self.model.warm_calls, 1)

        # Resuming observation wakes _warm immediately (well under the 5s poll interval).
        started = time.monotonic()
        self.service.control("enabled", {"value": True})
        reloaded = wait_for(lambda: (
            not voice.workers_unloaded
            and voice.readiness == {"asr": "ready", "model": "ready", "vision": "ready", "voice": "ready"}
            and self.transcriber.warm_calls >= 2
            and self.model.warm_calls >= 2
            and self.vision_model.warm_calls >= 2
            and len(self.created_workers) >= 2
        ), timeout=2.0)
        elapsed = time.monotonic() - started
        self.assertTrue(reloaded, f"workers did not reload on resume: readiness={voice.readiness}")
        self.assertLess(elapsed, 2.0)

    def test_zero_threshold_disables_paused_idle_unloading(self):
        for disabled_value in (0, -60):
            with self.subTest(paused_idle_unload_seconds=disabled_value):
                voice = self.make_service(enabled=True, voice_enabled=True,
                                          config={"paused_idle_unload_seconds": disabled_value})
                voice._warm_step()
                worker = self.created_workers[0]
                self.service.control("enabled", {"value": False})
                self.now += 86_400
                voice._warm_step()
                self.assertFalse(voice.workers_unloaded)
                self.assertEqual(self.transcriber.unload_calls, 0)
                self.assertEqual(self.model.unload_calls, 0)
                self.assertEqual(self.vision_model.unload_calls, 0)
                self.assertFalse(worker.terminated)
                self.service.stop()

    def test_disabling_voice_preference_stops_worker_and_warm_does_not_respawn_until_reenabled(self):
        voice = self.make_service(enabled=True, voice_enabled=True)
        voice._warm_step()
        first_worker = self.created_workers[0]
        self.assertEqual(voice.readiness["voice"], "ready")

        self.service.control("preferences", {"voice_enabled": False})
        self.assertTrue(first_worker.terminated)
        self.assertIsNone(voice.worker)
        self.assertEqual(voice.readiness["voice"], "idle")

        # Subsequent _warm_step ticks must NOT respawn voice_worker while voice_enabled=False.
        voice._warm_step()
        self.assertIsNone(voice.worker)
        self.assertEqual(len(self.created_workers), 1)
        self.assertEqual(voice.readiness["voice"], "idle")

        # Re-enabling voice_enabled wakes _warm and warms a fresh voice_worker.
        voice.warm_wake.clear()
        self.service.control("preferences", {"voice_enabled": True})
        self.assertTrue(voice.warm_wake.is_set())
        voice._warm_step()
        self.assertIsNotNone(voice.worker)
        self.assertEqual(len(self.created_workers), 2)
        self.assertEqual(voice.readiness["voice"], "ready")

    def test_unload_respects_active_dictation_capture_thread_even_after_done(self):
        voice = self.make_service(enabled=True, voice_enabled=True, config={"paused_idle_unload_seconds": 60})
        voice._warm_step()
        self.service.control("enabled", {"value": False})
        self.now += 120

        release = threading.Event()
        thread = threading.Thread(target=release.wait, args=(5,), daemon=True)
        thread.start()
        try:
            self.service.dictation.state = "done"
            self.service.dictation.capture = SimpleNamespace(thread=thread)
            voice._warm_step()
            self.assertFalse(voice.workers_unloaded)
            self.assertEqual(self.transcriber.unload_calls, 0)
        finally:
            release.set()
            thread.join(2)

        voice._warm_step()
        self.assertTrue(voice.workers_unloaded)
        self.assertEqual(self.transcriber.unload_calls, 1)

    def test_owner_consent_revocation_starts_paused_idle_timer(self):
        voice = self.make_service(enabled=True, voice_enabled=True, config={"paused_idle_unload_seconds": 60})
        self.store.execute("INSERT OR REPLACE INTO agreements VALUES ('owner','owner',1,'{}')")
        voice._warm_step()
        self.service.control("revoke", {"id": "owner"})
        self.assertFalse(self.service.gate.enabled)
        self.assertEqual(voice.paused_since, self.now)

        self.now += 60
        voice._warm_step()
        self.assertTrue(voice.workers_unloaded)
        self.assertEqual(self.transcriber.unload_calls, 1)
        self.assertEqual(self.model.unload_calls, 1)


if __name__ == "__main__":
    unittest.main()
