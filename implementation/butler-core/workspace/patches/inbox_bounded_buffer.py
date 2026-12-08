#!/usr/bin/env python3
"""BUG-028: unbounded inbox buffer.jsonl growth and per-message full-file JSON re-parsing.

``lib/inbox.py`` exists only in the installed workspace, so the fix ships as an
assertion-guarded patch instead of a repository copy of a live file.

Two compounding causes behind tg-userbot's 1.3-2.5 GB RSS / 89% heap fragmentation:

1. ``state/inbox/buffer.jsonl`` grew unboundedly (19 MB, 27,167 rows, 96.2% already
   processed) because nothing ever called ``inbox.prune()``. The patch drops processed
   rows older than 7 days (the same retention rule as ``prune(keep_days=7)``) whenever
   ``mark_processed()`` rewrites the buffer, keeping ``buffer.jsonl`` permanently bounded
   while retaining recent processed rows within 7 days.

2. Every call to ``buffer_message()`` (on every incoming Telegram message across all
   dialogs, and thousands of times during startup ``_backfill()``) called
   ``_existing_keys() -> _read_buffer()`` and ``admit_unadmitted() -> _read_buffer()``,
   each reading the entire file via ``BUFFER.read_text().splitlines()`` and parsing every
   row into Python dicts only to discard them immediately (~100-200 MB of transient
   allocations per message). The patch:
   - streams ``_read_buffer()`` and ``_write_buffer()`` line-by-line instead of
     materialising the whole file as a single string;
   - maintains a lightweight ``(st_ino, st_mtime_ns, st_size)``-keyed in-memory index
     of existing keys and whether any row has ``core_admitted is False``, updated in O(1)
     on appends and automatically rebuilt by streaming whenever another process modifies
     ``buffer.jsonl``;
   - makes ``admit_unadmitted()`` return ``0`` in O(1) when no unadmitted rows exist.

Usage (read-only unless --apply):
    inbox_bounded_buffer.py                   # check the installed file
    inbox_bounded_buffer.py --target FILE     # check another copy
    inbox_bounded_buffer.py --apply           # backup + atomic replace (needs the owner's go-ahead)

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

INSTALLED = Path.home() / ".openclaw/workspace-butler/lib/inbox.py"

# (original, patched) pairs; every original must occur exactly once for the patch to apply.
HUNKS = (
    # 1. Retention constant for automatic pruning in mark_processed().
    ('''MAX_AGE_DAYS = 3          # never process anything older than this


# ── time helpers''', '''MAX_AGE_DAYS = 3          # never process anything older than this
PRUNE_KEEP_DAYS = 7       # auto-prune processed rows older than this on rewrite


# ── time helpers'''),
    # 2. Streaming buffer I/O + stat-keyed lightweight in-memory index.
    ('''# ── buffer io ───────────────────────────────────────────────────────
def _read_buffer() -> list[dict]:
    if not BUFFER.exists():
        return []
    out = []
    for line in BUFFER.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _write_buffer(rows: list[dict]) -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BUFFER.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\\n" for r in rows))
    tmp.replace(BUFFER)


def _existing_keys() -> set[str]:
    return {r.get("key") for r in _read_buffer()}
''', '''# ── buffer io ───────────────────────────────────────────────────────
# BUG-028: stat-keyed lightweight index keeps steady-state dedup and catch-up checks O(1)
# without re-reading or parsing buffer.jsonl on every incoming message.
_cache_path: Optional[Path] = None
_cache_stat: Optional[tuple[int, int, int]] = None
_cache_keys: set[str] = set()
_cache_has_unadmitted: bool = False


def _buffer_stat() -> Optional[tuple[int, int, int]]:
    try:
        st = BUFFER.stat()
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _ensure_cache() -> None:
    global _cache_path, _cache_stat, _cache_keys, _cache_has_unadmitted
    stat = _buffer_stat()
    if _cache_path == BUFFER and _cache_stat == stat:
        return
    keys: set[str] = set()
    has_unadmitted = False
    if stat is not None:
        try:
            with open(BUFFER, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    key = row.get("key")
                    if key is not None:
                        keys.add(key)
                    if row.get("core_admitted") is False:
                        has_unadmitted = True
        except FileNotFoundError:
            stat = None
            keys = set()
            has_unadmitted = False
    _cache_path = BUFFER
    _cache_stat = stat
    _cache_keys = keys
    _cache_has_unadmitted = has_unadmitted


def _update_cache_from_rows(rows: list[dict]) -> None:
    global _cache_path, _cache_stat, _cache_keys, _cache_has_unadmitted
    _cache_path = BUFFER
    _cache_stat = _buffer_stat()
    _cache_keys = {r["key"] for r in rows if r.get("key") is not None}
    _cache_has_unadmitted = any(r.get("core_admitted") is False for r in rows)


def _record_append(key: str, unadmitted: bool,
                   prev_stat: Optional[tuple[int, int, int]], written_bytes: int) -> None:
    global _cache_path, _cache_stat, _cache_keys, _cache_has_unadmitted
    new_stat = _buffer_stat()
    same_chain = (
        new_stat is not None
        and (
            (prev_stat is None and new_stat[2] == written_bytes)
            or (prev_stat is not None and new_stat[0] == prev_stat[0]
                and new_stat[2] == prev_stat[2] + written_bytes)
        )
    )
    if same_chain and _cache_path == BUFFER:
        _cache_keys.add(key)
        if unadmitted:
            _cache_has_unadmitted = True
        _cache_stat = new_stat
    else:
        _cache_path = None
        _cache_stat = None


def _has_unadmitted() -> bool:
    _ensure_cache()
    return _cache_has_unadmitted


def _read_buffer() -> list[dict]:
    if not BUFFER.exists():
        return []
    out = []
    with open(BUFFER, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _write_buffer(rows: list[dict]) -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BUFFER.with_suffix(".jsonl.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\\n")
    tmp.replace(BUFFER)
    _update_cache_from_rows(rows)


def _existing_keys() -> set[str]:
    _ensure_cache()
    return _cache_keys
'''),
    # 3. admit_unadmitted(): O(1) short-circuit when no unadmitted rows exist.
    ('''def admit_unadmitted(limit: int = CATCH_UP_LIMIT) -> int:
    """Admit rows the core has not seen yet (it was down at buffer time). Returns how many it took."""
    core = _core()
    if not core_switched():
        return 0
    rows = _read_buffer()
''', '''def admit_unadmitted(limit: int = CATCH_UP_LIMIT) -> int:
    """Admit rows the core has not seen yet (it was down at buffer time). Returns how many it took."""
    core = _core()
    if not core_switched():
        return 0
    if not _has_unadmitted():
        return 0
    rows = _read_buffer()
'''),
    # 4. buffer_message(): keep the stat-keyed cache warm across steady-state appends.
    ('''    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    if core_switched():
        admit_unadmitted()
        row["core_admitted"] = _admit(_core(), row)
    with open(BUFFER, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\\n")
    return True
''', '''    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    if core_switched():
        admit_unadmitted()
        row["core_admitted"] = _admit(_core(), row)
    prev_stat = _cache_stat if _cache_path == BUFFER else None
    line = json.dumps(row, ensure_ascii=False) + "\\n"
    with open(BUFFER, "a", encoding="utf-8") as f:
        f.write(line)
    _record_append(key, row.get("core_admitted") is False, prev_stat, len(line.encode("utf-8")))
    return True
'''),
    # 5. mark_processed(): drop processed rows older than PRUNE_KEEP_DAYS when rewriting.
    ('''    if n:
        _write_buffer(rows)
        core = _core()
        if core_switched():
            # The classifier took these; the core keeps the fact without the text.
            for r in rows:
                if r.get("key") in keyset and r.get("processed"):
                    _admit(core, r, "message.processed")
    return n
''', '''    if n:
        # BUG-028: drop processed rows older than PRUNE_KEEP_DAYS while rewriting,
        # keeping buffer.jsonl permanently bounded instead of growing forever.
        marked = [r for r in rows if r.get("key") in keyset and r.get("processed")]
        keep = [r for r in rows
                if not (r.get("processed") and not _within_age(r.get("ts", ""), PRUNE_KEEP_DAYS))]
        _write_buffer(keep)
        core = _core()
        if core_switched():
            # The classifier took these; the core keeps the fact without the text.
            for r in marked:
                _admit(core, r, "message.processed")
    return n
'''),
)

REQUIRED = (
    "def _read_buffer() -> list[dict]:",
    "def _write_buffer(rows: list[dict]) -> None:",
    "def _existing_keys() -> set[str]:",
    "def admit_unadmitted(limit: int = CATCH_UP_LIMIT) -> int:",
    "def buffer_message(",
    "def mark_processed(keys) -> int:",
    "def prune(keep_days: int = 7) -> int:",
)


class UnexpectedShape(AssertionError):
    """The file is not the inbox library this patch was written for; nothing is changed."""


def state(text):
    """'patched', 'needed', or raise UnexpectedShape (including a file that is only partly patched)."""
    for marker in REQUIRED:
        if text.count(marker) != 1:
            raise UnexpectedShape(f"expected exactly one {marker!r}")
    counts = [(text.count(old), text.count(new)) for old, new in HUNKS]
    if all(c == (0, 1) for c in counts):
        return "patched"
    if all(c == (1, 0) for c in counts):
        return "needed"
    raise UnexpectedShape("the file is neither the original nor the patched shape "
                          f"(hunk counts original/patched: {counts})")


def revert(text):
    """The text as it was before the patch (used by tests as an unpatched control)."""
    if state(text) != "patched":
        return text
    for old, new in HUNKS:
        text = text.replace(new, old)
    return text


def apply_patch(text):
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


def write_patched(target, today=None):
    """Backup (never overwriting one) and atomic replace. Returns the backup path, or None when nothing changed."""
    target = Path(target)
    text = target.read_text()
    patched = apply_patch(text)
    if patched == text:
        return None
    stamp = (today or dt.date.today()).isoformat()
    backup = target.with_name(f"{target.name}.bak-bug028-{stamp}")
    if backup.exists():
        raise UnexpectedShape(f"{backup} already exists; refusing to overwrite a backup")
    shutil.copy2(target, backup)
    handle, temporary = tempfile.mkstemp(prefix=".inbox-", suffix=".py", dir=str(target.parent))
    try:
        with os.fdopen(handle, "w") as stream:
            stream.write(patched)
        shutil.copymode(target, temporary)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return backup


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--target", default=str(INSTALLED), help="inbox.py to check or patch")
    parser.add_argument("--apply", action="store_true", help="write the patch (backup first); default is a read-only check")
    args = parser.parse_args(argv)
    target = Path(args.target)
    try:
        current = state(target.read_text())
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
