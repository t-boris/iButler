#!/usr/bin/env python3
"""BUG-044: vault reconciliation treated a later edit of the target as "not applied" and could retry stale content.

``lib/vault.py`` exists only in the installed workspace, so the fix ships as an
assertion-guarded patch instead of a repository copy of a live file.

Before this patch, ``core_check(spec_path, sha256)`` answered ``{"applied": current == value["content"]}``
for every write kind except ``delete`` and ``append``. When reconciliation ran after a lost response
and the owner (or a later write) had already edited the target file, ``core_check`` reported
``{"applied": False}``, the vault adapter mapped that to ``NOT_DONE``, and ``Operations._retry_or_fail``
re-dispatched the old spec — overwriting the newer text with stale content.

This patch makes two orthogonal changes (touching ``write_spec`` and ``core_check`` only,
completely independent of BUG-035):

1. ``write_spec()`` captures the target's pre-image (existence and raw-byte SHA-256) in the spec
   JSON while leaving ``_spec_digest(kind, rel_path, content)`` unchanged so approval checksums
   and existing specs stay compatible.

2. ``core_check()`` keeps ``delete`` and ``append`` unchanged, and for full-content writes
   (``create``, ``edit``, ...) only answers ``pre_image_matches: True`` (safe to retry) when the
   target still matches the recorded pre-image (or, for a legacy ``create`` spec without a
   pre-image, when the target is still absent). Any other mismatch returns
   ``{"applied": False, "pre_image_matches": False, "unknown": True, "reason": ...}``, so the
   operation moves to ``needs_reconciliation`` for the owner instead of clobbering newer content.

Usage (read-only unless --apply):
    vault_reconcile_preimage.py                   # check the installed file
    vault_reconcile_preimage.py --target FILE     # check another copy
    vault_reconcile_preimage.py --apply           # backup + atomic replace (needs the owner's go-ahead)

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

INSTALLED = Path.home() / ".openclaw/workspace-butler/lib/vault.py"

# (original, patched) pairs; every original must occur exactly once for the patch to apply.
HUNKS = (
    # 1. write_spec(): record the target's pre-image while keeping _spec_digest unchanged.
    ('''def write_spec(kind: str, rel_path: str, content: str, *, action: str, reason: str, ensure_newline: bool,
               meta: dict, staged_id: Optional[str] = None) -> tuple[Path, str]:
    """The write as a file the core can apply later: content plus everything _write needs."""
    CORE_WRITES_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = _spec_digest(kind, rel_path, content)
    spec = CORE_WRITES_DIR / f"{digest[:24]}.json"
    spec.write_text(json.dumps({"kind": kind, "rel_path": rel_path, "content": content, "action": action,
                                "reason": reason, "ensure_newline": ensure_newline, "staged_id": staged_id,
                                "meta": {k: v for k, v in meta.items() if isinstance(v, (str, int, float, bool))},
                                "created_at": dt.datetime.utcnow().isoformat() + "Z"}, ensure_ascii=False))
    spec.chmod(0o600)
    return spec, digest
''', '''def write_spec(kind: str, rel_path: str, content: str, *, action: str, reason: str, ensure_newline: bool,
               meta: dict, staged_id: Optional[str] = None) -> tuple[Path, str]:
    """The write as a file the core can apply later: content plus everything _write needs."""
    target = _resolve_in_vault(rel_path)
    # BUG-044: record the target's pre-image so core_check can distinguish "write never happened"
    # from "target was modified later". _spec_digest stays unchanged so approval checksums remain valid.
    pre_image = {
        "exists": target.exists(),
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None,
    }
    CORE_WRITES_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = _spec_digest(kind, rel_path, content)
    spec = CORE_WRITES_DIR / f"{digest[:24]}.json"
    spec.write_text(json.dumps({"kind": kind, "rel_path": rel_path, "content": content, "action": action,
                                "reason": reason, "ensure_newline": ensure_newline, "staged_id": staged_id,
                                "meta": {k: v for k, v in meta.items() if isinstance(v, (str, int, float, bool))},
                                "pre_image": pre_image,
                                "created_at": dt.datetime.utcnow().isoformat() + "Z"}, ensure_ascii=False))
    spec.chmod(0o600)
    return spec, digest
'''),
    # 2. core_check(): require pre-image match before calling a full-content write "not applied".
    ('''def core_check(spec_path: str, sha256: str) -> dict:
    """Whether the vault already shows the effect of a spec (reconciliation after a lost answer)."""
    value = read_spec(spec_path, sha256)
    target = _resolve_in_vault(value["rel_path"])
    if value["kind"] == "delete":
        return {"applied": not target.exists()}
    if not target.exists():
        return {"applied": False}
    current = target.read_text()
    if value["kind"] == "append":
        return {"applied": value["content"].strip() in current}
    return {"applied": current == value["content"]}
''', '''def core_check(spec_path: str, sha256: str) -> dict:
    """Whether the vault already shows the effect of a spec (reconciliation after a lost answer)."""
    value = read_spec(spec_path, sha256)
    target = _resolve_in_vault(value["rel_path"])
    kind = value["kind"]
    if kind == "delete":
        return {"applied": not target.exists()}
    if kind == "append":
        if not target.exists():
            return {"applied": False}
        return {"applied": value["content"].strip() in target.read_text()}
    # BUG-044: full-content writes (create, edit, ...). Only answer pre_image_matches=True when
    # the target still matches the pre-image recorded with the spec; otherwise report unknown.
    if target.is_file() and target.read_text() == value["content"]:
        return {"applied": True}
    pre = value.get("pre_image")
    if isinstance(pre, dict) and isinstance(pre.get("exists"), bool):
        if pre["exists"] is False:
            if not target.exists():
                return {"applied": False, "pre_image_matches": True}
            return {
                "applied": False,
                "pre_image_matches": False,
                "unknown": True,
                "reason": "target exists with different content than spec (did not exist before write)",
            }
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == pre.get("sha256"):
            return {"applied": False, "pre_image_matches": True}
        return {
            "applied": False,
            "pre_image_matches": False,
            "unknown": True,
            "reason": "target changed since spec was created; refusing to treat as not applied",
        }
    if kind == "create" and not target.exists():
        return {"applied": False, "pre_image_matches": True}
    return {
        "applied": False,
        "pre_image_matches": False,
        "unknown": True,
        "reason": "target differs from spec and spec has no pre-image",
    }
'''),
)

REQUIRED = ("def _spec_digest(", "def write_spec(", "def read_spec(", "def core_check(", "def _resolve_in_vault(")


class UnexpectedShape(AssertionError):
    """The file is not the vault library this patch was written for; nothing is changed."""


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
    backup = target.with_name(f"{target.name}.bak-bug044-{stamp}")
    if backup.exists():
        raise UnexpectedShape(f"{backup} already exists; refusing to overwrite a backup")
    shutil.copy2(target, backup)
    handle, temporary = tempfile.mkstemp(prefix=".vault-", suffix=".py", dir=str(target.parent))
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
    parser.add_argument("--target", default=str(INSTALLED), help="vault.py to check or patch")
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
