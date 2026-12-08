#!/usr/bin/env python3
"""BUG-034: Bamberg news voice falls back from edge Dmitry to macOS Milena in almost every run.

``~/.openclaw/workspace-bamberg-news/lib/news_video.py`` is a deployed workspace fork of
the renderer, so the fix ships as an assertion-guarded patch instead of a repository copy
of a live file.

Two defects turned Microsoft's ``ru-RU-DmitryNeural`` WebSocket 1006 refusal on Russian
paragraphs into ~100% fallback to robotic macOS ``Milena`` and wasted minutes retrying a
broken voice on every scene:

1. ``_voice_chain("edge", voice, ...)`` jumped straight from ``("edge", "ru-RU-DmitryNeural")``
   to ``("macos", "Milena")`` with no free Multilingual neural edge backup in between.
   Microsoft's free Multilingual neural voices in the same ``edge-tts`` service
   (``en-US-AndrewMultilingualNeural`` / ``en-US-BrianMultilingualNeural`` for male,
   ``en-US-AvaMultilingualNeural`` / ``en-US-EmmaMultilingualNeural`` for female) synthesize
   full Russian news paragraphs reliably. Keeping ``ru-RU-DmitryNeural`` first means it
   resumes automatically as soon as Microsoft fixes it.

2. ``voice_health`` in ``make_scene_audio()`` was keyed only on ``provider`` (``"edge"``),
   not on ``provider:voice``, so Dmitry failing penalized backup edge voices too, and there
   was no render-wide circuit breaker to stop re-probing a voice that repeatedly closed
   connections during the same render. The patch tracks health per ``provider:voice`` and
   trips a circuit breaker after ``EDGE_TTS_CIRCUIT_BREAKER_THRESHOLD`` (2) consecutive
   whole-scene failures of a specific edge voice while still emitting accurate fallback
   warnings for ``run.json`` and owner notices.

Usage (read-only unless --apply):
    edge_voice_fallback.py                   # check the installed Bamberg file
    edge_voice_fallback.py --target FILE     # check another copy
    edge_voice_fallback.py --apply           # backup + atomic replace (needs the owner's go-ahead)

Exit codes: 0 = already patched (or applied), 1 = patch needed, 2 = the file has an
unexpected shape (or is only partly patched) and nothing was written.
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import os
import shutil
import sys
import tempfile
from pathlib import Path

INSTALLED = Path.home() / ".openclaw/workspace-bamberg-news/lib/news_video.py"

# (original, patched) pairs; every original must occur exactly once for the patch to apply.
HUNKS = (
    # 1. Constants: neural Multilingual edge backups and circuit-breaker threshold.
    ('''# Free Microsoft neural voices via edge-tts; no API key and no billing involved.
EDGE_TTS_DEFAULT_VOICE = "ru-RU-DmitryNeural"
EDGE_TTS_BASELINE_WPM = 175
# The service sometimes closes a connection before sending audio; a retry succeeds.
EDGE_TTS_ATTEMPTS = 3
EDGE_TTS_RETRY_SECONDS = 2.0
MACOS_FALLBACK_VOICE = "Milena"
''', '''# Free Microsoft neural voices via edge-tts; no API key and no billing involved.
EDGE_TTS_DEFAULT_VOICE = "ru-RU-DmitryNeural"
# Free neural Multilingual edge-tts backups when a locale-specific voice refuses
# connections (BUG-034: ru-RU-DmitryNeural / ru-RU-SvetlanaNeural close WebSocket 1006
# on Russian paragraphs while Multilingual neural voices synthesize them cleanly).
EDGE_TTS_FALLBACK_VOICES: dict[str, tuple[str, ...]] = {
    "ru-RU-DmitryNeural": ("en-US-AndrewMultilingualNeural", "en-US-BrianMultilingualNeural"),
    "ru-RU-SvetlanaNeural": ("en-US-AvaMultilingualNeural", "en-US-EmmaMultilingualNeural"),
}
EDGE_TTS_BASELINE_WPM = 175
# The service sometimes closes a connection before sending audio; a retry succeeds.
EDGE_TTS_ATTEMPTS = 3
EDGE_TTS_RETRY_SECONDS = 2.0
# Stop re-probing a specific edge voice for the rest of the render after this many
# consecutive whole-scene failures (BUG-034).
EDGE_TTS_CIRCUIT_BREAKER_THRESHOLD = 2
MACOS_FALLBACK_VOICE = "Milena"
'''),
    # 2. make_scene_audio(): per-voice health isolation and render-wide circuit breaker.
    ('''def make_scene_audio(
    scene: dict[str, Any],
    out_path: Path,
    *,
    tts: str,
    voice: str,
    rate: int,
    approval: str | None,
    max_usd: float | None,
    tempo: float = TTS_TEMPO,
    edge_allowed: bool = True,
    voice_health: dict[str, str] | None = None,
) -> tuple[float, list[str]]:
    """Voice one scene with the first working voice of the chain.

    `voice_health` lives for one render: a voice that failed a whole scene gets a single
    attempt in the next scenes until it works again, so a service that is down for minutes
    costs one scene's retries, not every scene's (2026-12-03: edge-tts outage, 9.6-minute
    Bamberg render against a 10-minute shell limit)."""
    narration = str(scene.get("narration", "")).strip()
    hint = float(scene.get("duration_hint", 0) or 0)
    warnings: list[str] = []
    if not narration or tts == "none":
        seconds = max(hint, estimate_narration_seconds(narration), 2.0)
        _silence(out_path, seconds)
        if narration and tts == "none":
            warnings.append(f"scene {scene['id']}: caption-only; TTS disabled")
        return seconds, warnings
    chain = _voice_chain(tts, voice, edge_allowed)
    failures: list[str] = []
    for provider, provider_voice in chain:
        try:
            if provider == "openai":
                _tts_openai(narration, out_path, voice=provider_voice, approval=approval, max_usd=max_usd, tempo=tempo)
            elif provider == "edge":
                attempts = 1 if voice_health is not None and provider in voice_health else EDGE_TTS_ATTEMPTS
                _tts_edge(narration, out_path, voice=provider_voice, rate=rate, tempo=tempo, attempts=attempts)
            else:
                _tts_macos(narration, out_path, voice=provider_voice, rate=rate, tempo=tempo)
            _require_audible_audio(out_path)
        except PaidAPIApprovalRequired:
            raise
        except RenderError as exc:
            failures.append(f"{provider} {provider_voice}: {_short_reason(exc)}")
            if voice_health is not None:
                voice_health[provider] = failures[-1]
            continue
        if voice_health is not None:
            voice_health.pop(provider, None)
        if failures:
            requested = " ".join(chain[0])
            warnings.append(
                _voice_fallback_warning(scene["id"], requested, f"{provider} {provider_voice}", "; ".join(failures))
            )
        seconds = max(_duration(out_path) + 0.45, hint, 2.0)
        return seconds, warnings
    raise RenderError(f"scene {scene['id']}: narration unavailable: {'; '.join(failures)}")
''', '''def _voice_health_key(provider: str, provider_voice: str) -> str:
    return f"{provider}:{provider_voice}"


def _voice_health_state(voice_health: dict[str, Any] | None, provider: str, provider_voice: str) -> tuple[int, str]:
    """Return ``(consecutive_scene_failures, last_reason)`` for one specific voice."""
    if voice_health is None:
        return 0, ""
    entry = voice_health.get(_voice_health_key(provider, provider_voice))
    if isinstance(entry, dict):
        return int(entry.get("failures", 1) or 0), str(entry.get("reason", ""))
    if isinstance(entry, str) and entry:
        return 1, entry
    if isinstance(entry, int) and not isinstance(entry, bool):
        return max(0, entry), ""
    return 0, ""


def make_scene_audio(
    scene: dict[str, Any],
    out_path: Path,
    *,
    tts: str,
    voice: str,
    rate: int,
    approval: str | None,
    max_usd: float | None,
    tempo: float = TTS_TEMPO,
    edge_allowed: bool = True,
    voice_health: dict[str, Any] | None = None,
) -> tuple[float, list[str]]:
    """Voice one scene with the first working voice of the chain.

    `voice_health` lives for one render and tracks each ``provider:voice``
    separately so a failing voice never penalizes neural backups. After one failed
    scene a voice gets a single probe attempt on the next scene until it recovers;
    after ``EDGE_TTS_CIRCUIT_BREAKER_THRESHOLD`` consecutive failed scenes that
    edge voice is skipped for the rest of the render (BUG-034)."""
    narration = str(scene.get("narration", "")).strip()
    hint = float(scene.get("duration_hint", 0) or 0)
    warnings: list[str] = []
    if not narration or tts == "none":
        seconds = max(hint, estimate_narration_seconds(narration), 2.0)
        _silence(out_path, seconds)
        if narration and tts == "none":
            warnings.append(f"scene {scene['id']}: caption-only; TTS disabled")
        return seconds, warnings
    chain = _voice_chain(tts, voice, edge_allowed)
    failures: list[str] = []
    for provider, provider_voice in chain:
        health_key = _voice_health_key(provider, provider_voice)
        prior_failures, prior_reason = _voice_health_state(voice_health, provider, provider_voice)
        if (
            provider == "edge"
            and EDGE_TTS_CIRCUIT_BREAKER_THRESHOLD > 0
            and prior_failures >= EDGE_TTS_CIRCUIT_BREAKER_THRESHOLD
        ):
            detail = prior_reason or f"{provider} {provider_voice}: previously failed"
            failures.append(f"{detail} (skipped after {prior_failures} failed scenes)")
            continue
        try:
            if provider == "openai":
                _tts_openai(narration, out_path, voice=provider_voice, approval=approval, max_usd=max_usd, tempo=tempo)
            elif provider == "edge":
                attempts = 1 if prior_failures > 0 else EDGE_TTS_ATTEMPTS
                _tts_edge(narration, out_path, voice=provider_voice, rate=rate, tempo=tempo, attempts=attempts)
            else:
                _tts_macos(narration, out_path, voice=provider_voice, rate=rate, tempo=tempo)
            _require_audible_audio(out_path)
        except PaidAPIApprovalRequired:
            raise
        except RenderError as exc:
            failure_entry = f"{provider} {provider_voice}: {_short_reason(exc)}"
            failures.append(failure_entry)
            if voice_health is not None:
                voice_health[health_key] = {"failures": prior_failures + 1, "reason": failure_entry}
            continue
        if voice_health is not None:
            voice_health.pop(health_key, None)
        if failures:
            requested = " ".join(chain[0])
            warnings.append(
                _voice_fallback_warning(scene["id"], requested, f"{provider} {provider_voice}", "; ".join(failures))
            )
        seconds = max(_duration(out_path) + 0.45, hint, 2.0)
        return seconds, warnings
    raise RenderError(f"scene {scene['id']}: narration unavailable: {'; '.join(failures)}")
'''),
    # 3. _voice_chain(): append neural Multilingual edge backups before macOS Milena.
    ('''def _voice_chain(tts: str, voice: str, edge_allowed: bool) -> list[tuple[str, str]]:
    """The requested voice first, then the backups. edge is skipped when its export is not allowed."""
    if tts == "openai":
        chain = [("openai", voice)]
        if edge_allowed:
            chain.append(("edge", EDGE_TTS_DEFAULT_VOICE))
    elif tts == "edge":
        chain = [("edge", voice)]
    elif tts == "macos":
        return [("macos", voice)]
    else:
        raise RenderError(f"unsupported TTS provider: {tts}")
    chain.append(("macos", MACOS_FALLBACK_VOICE))
    return chain
''', '''def _edge_voice_candidates(voice: str) -> list[tuple[str, str]]:
    """Requested edge voice first, then configured neural Multilingual backups (deduplicated)."""
    candidates = [("edge", voice)]
    for backup in EDGE_TTS_FALLBACK_VOICES.get(voice, ()):
        entry = ("edge", backup)
        if entry not in candidates:
            candidates.append(entry)
    return candidates


def _voice_chain(tts: str, voice: str, edge_allowed: bool) -> list[tuple[str, str]]:
    """The requested voice first, then the backups. edge is skipped when its export is not allowed."""
    if tts == "openai":
        chain = [("openai", voice)]
        if edge_allowed:
            chain.extend(_edge_voice_candidates(EDGE_TTS_DEFAULT_VOICE))
    elif tts == "edge":
        chain = _edge_voice_candidates(voice)
    elif tts == "macos":
        return [("macos", voice)]
    else:
        raise RenderError(f"unsupported TTS provider: {tts}")
    chain.append(("macos", MACOS_FALLBACK_VOICE))
    return chain
'''),
    # 4. render_episode(): widen voice_health annotation for structured per-voice entries.
    ('''        voice_health: dict[str, str] = {}
''', '''        voice_health: dict[str, Any] = {}
'''),
)

REQUIRED = (
    "def _tts_edge(",
    "def make_scene_audio(",
    "def _voice_chain(",
    "def voice_degradation_notice(",
)


class UnexpectedShape(AssertionError):
    """The file is not the news_video renderer this patch was written for; nothing is changed."""


def state(text: str) -> str:
    """'patched', 'needed', or raise UnexpectedShape (including a file that is only partly patched)."""
    for marker in REQUIRED:
        if text.count(marker) != 1:
            raise UnexpectedShape(f"expected exactly one {marker!r}")
    counts = [(text.count(old), text.count(new)) for old, new in HUNKS]
    if all(c == (0, 1) for c in counts):
        return "patched"
    if all(c == (1, 0) for c in counts):
        return "needed"
    raise UnexpectedShape(
        "the file is neither the original nor the patched shape "
        f"(hunk counts original/patched: {counts})"
    )


def revert(text: str) -> str:
    """The text as it was before the patch (used by tests as an unpatched control)."""
    if state(text) != "patched":
        return text
    for old, new in HUNKS:
        text = text.replace(new, old)
    return text


def apply_patch(text: str) -> str:
    """The patched source. Already patched text is returned unchanged; a changed shape raises."""
    if state(text) == "patched":
        return text
    patched = text
    for old, new in HUNKS:
        patched = patched.replace(old, new)
    ast.parse(patched)                       # never produce a file that does not compile
    if state(patched) != "patched":
        raise UnexpectedShape("the patch did not produce the expected shape")
    return patched


def write_patched(target: str | Path, today: dt.date | None = None) -> Path | None:
    """Backup (never overwriting one) and atomic replace. Returns the backup path, or None when nothing changed."""
    target = Path(target)
    text = target.read_text(encoding="utf-8")
    patched = apply_patch(text)
    if patched == text:
        return None
    stamp = (today or dt.date.today()).isoformat()
    backup = target.with_name(f"{target.name}.bak-bug034-{stamp}")
    if backup.exists():
        raise UnexpectedShape(f"{backup} already exists; refusing to overwrite a backup")
    shutil.copy2(target, backup)
    handle, temporary = tempfile.mkstemp(prefix=".news_video-", suffix=".py", dir=str(target.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(patched)
        shutil.copymode(target, temporary)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return backup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--target", default=str(INSTALLED), help="news_video.py to check or patch")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the patch (backup first); default is a read-only check",
    )
    args = parser.parse_args(argv)
    target = Path(args.target)
    try:
        current = state(target.read_text(encoding="utf-8"))
    except (OSError, UnexpectedShape) as error:
        print(f"unexpected: {error}", file=sys.stderr)
        return 2
    if current == "patched":
        print(f"{target}: already patched")
        return 0
    if not args.apply:
        print(f"{target}: patch needed (run with --apply to write it)")
        return 1
    try:
        backup = write_patched(target)
    except UnexpectedShape as error:
        print(f"unexpected: {error}", file=sys.stderr)
        return 2
    print(f"{target}: patched; backup {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
