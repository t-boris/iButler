#!/usr/bin/env python3
"""BUG-035: stub deletions waited for an approval nobody gave; the library crashed after submitting them.

``lib/vault.py`` exists only in the installed workspace, so the fix ships as an
assertion-guarded patch instead of a repository copy of a live file.

Two defects on the delete path through the core (the ``vault`` scenario switched on):

1. ``delete()`` routed the request through ``_via_core`` BEFORE it read the stub's own
   frontmatter. The owner's rule that allows removing a butler-managed research-queue stub

       match: { kind: delete, path: "Research/To Research/**", managed_by: ai-butler }

   can only match when ``managed_by`` is part of the request, so on the core path it
   never matched, every delete fell to the catch-all ``confirm`` rule and the owner was
   asked about 5-7 stub deletions a day that nobody answered (262 operations, 0 approved,
   226 expired). The patch reads ``managed_by`` and ``type`` from the TARGET's frontmatter
   (never from the caller, like ``append()`` and ``move()``) and passes ``managed_by``
   along only for a butler-managed ``research-queue`` stub. Everything else is routed as
   before: no ``managed_by`` means the same ``confirm`` decision, and the function-level
   guard that refuses anything that is not such a stub still runs when the core applies it.

2. ``delete()`` passes ``{"action": "delete"}`` as request metadata (the catch-all rule
   matches on it), and ``_via_core`` forwarded that metadata into ``_audit(kind, rel_path,
   decision, ...)``, whose first parameter is itself called ``action`` (the operation kind). Every delete that waited
   for approval (and every block or refusal) therefore raised ``TypeError: _audit() got
   multiple values for argument 'action'`` AFTER the core had already created the operation:
   the caller crashed, and none of the 262 waiting deletes has an audit line. The patch keeps
   ``action`` in the request (routing) and drops it from the audit metadata only.

Usage (read-only unless --apply):
    vault_delete_managed_by.py                   # check the installed file
    vault_delete_managed_by.py --target FILE     # check another copy
    vault_delete_managed_by.py --apply           # backup + atomic replace (needs the owner's go-ahead)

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
    # 1. delete(): eligibility comes from the target's own frontmatter before the core routing.
    ('''    content = target.read_text()
    if not _APPLYING and core_switched():
        return _via_core("delete", rel_path, content, False, {"action": "delete"})
    fm = _frontmatter_fields(content)
    managed_by = fm.get("managed_by")
    doc_type = fm.get("type")
''', '''    content = target.read_text()
    fm = _frontmatter_fields(content)
    managed_by = fm.get("managed_by")
    doc_type = fm.get("type")
    if not _APPLYING and core_switched():
        # BUG-035: the rule that allows removing a butler-managed research-queue stub needs `managed_by`
        # in the request, and it must come from the target's own frontmatter, never from the caller.
        # Anything else is routed as before (no `managed_by` -> the same confirm decision).
        meta = {"action": "delete"}
        if managed_by == "ai-butler" and doc_type == "research-queue":
            meta["managed_by"] = managed_by
        return _via_core("delete", rel_path, content, False, meta)
'''),
    # 2a. _via_core(): `meta["action"]` steers the rules; _audit() already has its own `action` parameter.
    ('''    action, reason = decide(kind, rel_path, **meta)
    if action == "block":
        _audit(kind, rel_path, action, reason, 0, None, **meta)
''', '''    action, reason = decide(kind, rel_path, **meta)
    # BUG-035: `meta["action"]` (delete) steers the rules; _audit() already has its own `action` parameter.
    audit_meta = {key: value for key, value in meta.items() if key != "action"}
    if action == "block":
        _audit(kind, rel_path, action, reason, 0, None, **audit_meta)
'''),
    # 2b. the waiting-for-approval record.
    ('''        audit_id = _audit(kind, rel_path, action, reason, 0, None, staged_id=staged_id, core_operation=op["id"], **meta)
''', '''        audit_id = _audit(kind, rel_path, action, reason, 0, None, staged_id=staged_id, core_operation=op["id"],
                          **audit_meta)
'''),
    # 2c. the core's refusal.
    ('''        _audit(kind, rel_path, "block", f"core: {op.get('reason')}", 0, None, **meta)
''', '''        _audit(kind, rel_path, "block", f"core: {op.get('reason')}", 0, None, **audit_meta)
'''),
)

REQUIRED = ("def _via_core(", "def core_switched(", "def _frontmatter_fields(", "def delete(rel_path: str)")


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
    backup = target.with_name(f"{target.name}.bak-bug035-{stamp}")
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
