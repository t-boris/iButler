"""System 1 in shadow mode (DEC-047, DEC-057): a local decision model that predicts, never acts.

The router (`s1-llm-auto-router`, mmBERT-small pruned, ONNX int8, MIT) lives
under the core's model directory and runs on the CPU in a few milliseconds.
``Shadow`` records its category and difficulty next to the route the rules
and System 2 actually took; the evaluation criteria stay open until the owner
agrees them. Without the model files or the runtime the shadow records nothing.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from pathlib import Path

MODEL_DIR = Path(os.environ.get("BUTLER_CORE_MODELS", Path.home() / ".local/share/butler-core/models")) / "s1-llm-auto-router"
CATEGORIES = ("coding", "agentic", "math", "knowledge", "long_context", "tool_use", "design", "summarisation", "general")
MAX_TOKENS = 512


def softmax(values, temperature=1.0):
    scaled = [v / temperature for v in values]
    top = max(scaled)
    weights = [math.exp(v - top) for v in scaled]
    total = sum(weights)
    return [w / total for w in weights]


class RouterModel:
    """``predict(text)`` → (label, confidence) where label is ``<category>/d<difficulty>``."""

    name = "s1-llm-auto-router"

    def __init__(self, directory=MODEL_DIR, *, lazy=False):
        self.directory = Path(directory)
        self.session = self.tokenizer = None
        self.meta = {}
        self.error = None
        self.last_latency_ms = None
        self.load_ms = None
        self._lazy = bool(lazy)
        self._loading = False
        self._thread = None
        self._ready = threading.Event()
        self._state_lock = threading.Lock()
        self._load_lock = threading.Lock()

    def _load_artifacts(self):
        import onnxruntime
        from tokenizers import Tokenizer
        meta = json.loads((self.directory / "meta.json").read_text())
        tokenizer = Tokenizer.from_file(str(self.directory / "tokenizer/tokenizer.json"))
        session = onnxruntime.InferenceSession(str(self.directory / "model.gq.onnx"),
                                               providers=["CPUExecutionProvider"])
        return meta, tokenizer, session

    def _load_sync(self):
        with self._load_lock:
            with self._state_lock:
                if self.session is not None:
                    self._loading = False
                    self._ready.set()
                    return True
                if self.error is not None:
                    self._loading = False
                    self._ready.set()
                    return False
                self._loading = True
            started = time.perf_counter()
            try:
                meta, tokenizer, session = self._load_artifacts()
            except Exception as error:  # missing files or runtime: shadow stays silent, never breaks admission
                elapsed = round((time.perf_counter() - started) * 1000, 2)
                with self._state_lock:
                    self.error = f"{type(error).__name__}"
                    self.session = None
                    self.load_ms = elapsed
                    self._loading = False
                    self._ready.set()
                return False
            elapsed = round((time.perf_counter() - started) * 1000, 2)
            with self._state_lock:
                self.meta = meta
                self.tokenizer = tokenizer
                self.session = session
                self.load_ms = elapsed
                self._loading = False
                self._ready.set()
            return True

    def start_loading(self):
        """Warm the ONNX session on one background daemon thread; safe to call repeatedly."""
        with self._state_lock:
            if self.session is not None or self.error is not None:
                return None
            if self._loading:
                return self._thread
            self._loading = True
            thread = threading.Thread(target=self._load_sync, name="system1-load", daemon=True)
            self._thread = thread
        try:
            thread.start()
        except Exception as error:
            with self._state_lock:
                self.error = f"{type(error).__name__}"
                self._loading = False
                self._ready.set()
            return None
        return thread

    def wait_loaded(self, timeout=None):
        """Wait for an in-progress or completed load and report whether the model is ready."""
        self._ready.wait(timeout)
        with self._state_lock:
            return self.session is not None

    def available(self):
        with self._state_lock:
            if self.session is not None:
                return True
            if self.error is not None or self._lazy or self._thread is not None:
                return False
        return self._load_sync()

    def predict(self, text):
        if not self.available():
            with self._state_lock:
                reason = "loading" if self._loading else (self.error or "not loaded")
            raise RuntimeError(f"model unavailable: {reason}")
        import numpy
        encoded = self.tokenizer.encode(str(text)[:4000])
        ids = encoded.ids[:MAX_TOKENS]
        mask = encoded.attention_mask[:MAX_TOKENS]
        started = time.perf_counter()
        outputs = self.session.run(None, {"input_ids": numpy.array([ids], dtype=numpy.int64),
                                          "attention_mask": numpy.array([mask], dtype=numpy.int64)})
        self.last_latency_ms = round((time.perf_counter() - started) * 1000, 2)
        temperatures = self.meta.get("temperatures", {})
        category = softmax(list(map(float, outputs[0][0])), float(temperatures.get("category", 1.0)))
        difficulty = softmax(list(map(float, outputs[1][0])), float(temperatures.get("difficulty", 1.0)))
        best = max(range(len(category)), key=category.__getitem__)
        level = max(range(len(difficulty)), key=difficulty.__getitem__) + 1
        label = f"{CATEGORIES[best] if best < len(CATEGORIES) else best}/d{level}"
        return label, round(category[best], 4)

    def health(self):
        avail = self.available()
        with self._state_lock:
            return {"name": self.name, "available": avail, "loading": self._loading, "error": self.error,
                    "directory": str(self.directory), "load_ms": self.load_ms,
                    "last_latency_ms": self.last_latency_ms}


def lazy_load(directory=MODEL_DIR):
    """Return a lazy ``RouterModel`` without importing onnxruntime or loading weights yet.

    Returns ``None`` immediately when the model file is absent; otherwise the caller starts
    background loading via ``model.start_loading()`` after the daemon socket is open.
    """
    path = Path(directory)
    if not (path / "model.gq.onnx").is_file():
        return None
    return RouterModel(path, lazy=True)


def load(directory=MODEL_DIR, *, eager=True):
    if not eager:
        return lazy_load(directory)
    model = RouterModel(directory)
    return model if model.available() else None
