"""Obsidian Write Adapter — the only sanctioned write path to the vault.

Enforces ~/.openclaw/workspace-butler/policies/write.yaml.
Implements spec section 9 of docs/AI-Butler-Architecture.md.

Public functions:
    read(rel_path) -> str
    append(rel_path, content, kind="append", **meta) -> WriteResult
    create(rel_path, content, kind="create", **meta) -> WriteResult
    edit(rel_path, new_content, kind="edit", **meta) -> WriteResult
    rename_project_folder(old_name, new_name) -> WriteResult
    status_transition(task_id, old_status, new_status) -> WriteResult
    stage(rel_path, content, **meta) -> StagedWrite
    apply_staged(staged_id) -> WriteResult

Every write is policy-checked, schema-validated, snapshot-backed-up, and audited.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, Literal, Optional

# yaml is the only non-stdlib dep. Available in macOS Python 3 via `pip install pyyaml`.
try:
    import yaml
except ImportError:
    sys.stderr.write("ERROR: pyyaml not installed. Run: pip3 install pyyaml\n")
    raise

# ───────────────────────────────────────────────────────────────────
# Paths
# ───────────────────────────────────────────────────────────────────
WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
POLICY_FILE = WORKSPACE / "policies" / "write.yaml"
LOG_DIR = WORKSPACE / "logs"
SNAPSHOT_DIR = LOG_DIR / "obsidian-snapshots"
AUDIT_LOG = LOG_DIR / "obsidian-writes.jsonl"
STAGING_DIR = WORKSPACE / "state" / "staged-writes"
CORE_WRITES_DIR = WORKSPACE / "state" / "core-writes"


# ───────────────────────────────────────────────────────────────────
# butler-core path (W6, REQ-023): while the `vault` scenario is switched on, every
# write that the policy allows or wants confirmed becomes a core operation. The
# decision, schema check, snapshot and audit stay here; the core checks the
# persona's source scope, keeps the owner's approval bound to the exact content
# (checksum of the spec) and applies the write by calling this module again
# with `core-apply`. A `block` decision stays a local refusal.
# ───────────────────────────────────────────────────────────────────
_APPLYING = False          # set while butler-core runs core-apply: the guard must not recurse


class CoreRefused(RuntimeError):
    """butler-core did not complete the write; nothing was written and nothing is repeated."""


def _core():
    try:
        from lib import butler_core_client
    except ImportError:
        return None
    return butler_core_client


def core_switched() -> bool:
    core = _core()
    return bool(core and core.switched("vault"))


def _spec_digest(kind: str, rel_path: str, content: str) -> str:
    return hashlib.sha256(f"{kind}\n{rel_path}\n".encode() + content.encode()).hexdigest()


def write_spec(kind: str, rel_path: str, content: str, *, action: str, reason: str, ensure_newline: bool,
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


def read_spec(path: str, sha256: str) -> dict:
    spec = Path(path)
    if not spec.is_file() or spec.resolve().parent != CORE_WRITES_DIR.resolve():
        raise VaultPathError(f"no such spec: {path}")
    value = json.loads(spec.read_text())
    if _spec_digest(value["kind"], value["rel_path"], value["content"]) != sha256:
        raise PolicyError("spec checksum does not match the approved operation")
    return value


def _via_core(kind: str, rel_path: str, content: str, ensure_newline: bool, meta: dict) -> "WriteResult":
    action, reason = decide(kind, rel_path, **meta)
    # BUG-035: `meta["action"]` (delete) steers the rules; _audit() already has its own `action` parameter.
    audit_meta = {key: value for key, value in meta.items() if key != "action"}
    if action == "block":
        _audit(kind, rel_path, action, reason, 0, None, **audit_meta)
        raise PolicyError(f"{kind} on {rel_path} blocked: {reason}")
    staged_id = None
    if action in ("confirm", "stage_then_confirm"):
        staged_id = stage(rel_path, content, reason=reason, kind=kind, **meta).staged_id   # the owner can read the diff
    spec, digest = write_spec(kind, rel_path, content, action=action, reason=reason, ensure_newline=ensure_newline,
                              meta=meta, staged_id=staged_id)
    core = _core()
    op_kind = "vault.write" if action == "allow" else "vault.write_confirmed"
    principal = os.environ.get("BUTLER_CORE_PRINCIPAL", "agent:butler")
    try:
        op = core.Client().execute(op_kind, "butler", "vault:" + re.sub(r"[^A-Za-z0-9._/-]", "_", rel_path)[:200],
                                   {"spec": str(spec), "sha256": digest, "kind": kind, "rel_path": rel_path,
                                    "action": action, "staged_id": staged_id, "bytes": len(content.encode())},
                                   f"vault:{digest[:24]}", principal=principal, timeout=120)
    except core.CoreUnavailable:
        raise CoreRefused("butler-core недоступно — запись в vault не выполнена, повторите позже") from None
    except core.CoreError as error:
        raise CoreRefused(f"butler-core отказало: {error.code}: {error.message}") from None
    state = op.get("state")
    if state == "succeeded":
        result = op.get("result") or {}
        return WriteResult(True, rel_path, action, int(result.get("bytes_written") or 0), result.get("snapshot"),
                           result.get("audit_id") or op["id"])
    if state == "awaiting_approval":
        audit_id = _audit(kind, rel_path, action, reason, 0, None, staged_id=staged_id, core_operation=op["id"],
                          **audit_meta)
        return WriteResult(False, rel_path, action, 0, None, audit_id)
    if state == "denied":
        _audit(kind, rel_path, "block", f"core: {op.get('reason')}", 0, None, **audit_meta)
        raise PolicyError(f"{kind} on {rel_path} refused by butler-core: {op.get('reason')}")
    if state in ("requested", "dispatching", "running"):
        raise CoreRefused(f"операция {op['id']} ещё выполняется в butler-core; не повторяйте запись")
    raise CoreRefused(f"операция {op['id']}: {state} — {op.get('reason') or 'без причины'}")


def core_apply(spec_path: str, sha256: str, operation: Optional[str] = None) -> "WriteResult":
    """Run by butler-core only: apply a spec whose content the core recorded (and the owner approved when needed)."""
    global _APPLYING
    value = read_spec(spec_path, sha256)
    meta = dict(value.get("meta") or {})
    if operation: meta["core_operation"] = operation
    if value.get("staged_id"): meta["approved_from_staged"] = value["staged_id"]
    _APPLYING = True
    try:
        if value["kind"] == "delete":
            return delete(value["rel_path"])
        return _write(value["kind"], value["rel_path"], value["content"], ensure_newline=bool(value.get("ensure_newline")),
                      _force_allow=True, **meta)
    finally:
        _APPLYING = False


def core_check(spec_path: str, sha256: str) -> dict:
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


# ───────────────────────────────────────────────────────────────────
# Errors
# ───────────────────────────────────────────────────────────────────
class PolicyError(Exception):
    """Raised when a write violates policy."""


class SchemaError(Exception):
    """Raised when content fails schema validation."""


class VaultPathError(Exception):
    """Raised when a path escapes the vault or is otherwise invalid."""


# ───────────────────────────────────────────────────────────────────
# Data classes
# ───────────────────────────────────────────────────────────────────
WriteAction = Literal["allow", "stage_then_confirm", "confirm", "block"]


@dataclasses.dataclass
class WriteResult:
    ok: bool
    path: str
    action: WriteAction
    bytes_written: int
    snapshot: Optional[str]
    audit_id: str


@dataclasses.dataclass
class StagedWrite:
    staged_id: str
    target_path: str
    staging_path: str
    kind: str
    created_at: str
    reason: str


# ───────────────────────────────────────────────────────────────────
# Policy loading
# ───────────────────────────────────────────────────────────────────
_policy_cache: Optional[dict] = None


def load_policy() -> dict:
    global _policy_cache
    if _policy_cache is None:
        with open(POLICY_FILE) as f:
            _policy_cache = yaml.safe_load(f)
    return _policy_cache


def vault_root() -> Path:
    return Path(load_policy()["vault"]["path"]).expanduser()


# ───────────────────────────────────────────────────────────────────
# Path safety
# ───────────────────────────────────────────────────────────────────
def _resolve_in_vault(rel_path: str) -> Path:
    """Resolve a vault-relative path and verify it stays inside the vault."""
    root = vault_root().resolve()
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise VaultPathError(f"path escapes vault: {rel_path}")
    return target


def _expand_template(template: str, **vars: str) -> str:
    """Replace {VAR} tokens. Used for daily-note path."""
    out = template
    for k, v in vars.items():
        out = out.replace("{" + k + "}", v)
    return out


def daily_note_path(date: Optional[dt.date] = None) -> str:
    """Returns the vault-relative path for a daily note, per write.yaml."""
    d = date or dt.date.today()
    tmpl = load_policy()["paths"]["daily_notes"]
    return _expand_template(
        tmpl,
        **{"YYYY": str(d.year), "MM": f"{d.month:02d}", "DD": f"{d.day:02d}",
           "YYYY-MM-DD": d.isoformat()}
    )


# ───────────────────────────────────────────────────────────────────
# Policy evaluation
# ───────────────────────────────────────────────────────────────────
def _match_rule(rule: dict, kind: str, rel_path: str, **meta: Any) -> bool:
    """Return True if `rule['match']` matches the request."""
    m = rule.get("match", {})

    # `kind` can be a string or "any"
    rk = m.get("kind")
    if rk and rk != "any" and rk != kind:
        return False

    # `path` is a glob
    rp = m.get("path")
    if rp and not fnmatch.fnmatch(rel_path, rp):
        return False

    # `status_transition` extras
    if kind == "status_transition":
        allowed_pairs = m.get("allowed_from_to")
        if allowed_pairs is not None:
            pair = [meta.get("old_status"), meta.get("new_status")]
            if pair not in allowed_pairs:
                return False
        to_vals = m.get("to")
        if to_vals is not None and meta.get("new_status") not in to_vals:
            return False

    # `existing_author` extra
    ea = m.get("existing_author")
    if ea and meta.get("existing_author") != ea:
        return False

    # `has_source_metadata` extra
    hsm = m.get("has_source_metadata")
    if hsm is True and not meta.get("source_metadata"):
        return False

    # `managed_by` extra (e.g. only delete butler-managed stubs)
    mb = m.get("managed_by")
    if mb and meta.get("managed_by") != mb:
        return False

    # `from` (provenance) extra
    frm = m.get("from")
    if frm and meta.get("from") not in frm:
        return False

    # `action` extras (delete/rename/bulk_rewrite)
    act = m.get("action")
    if act and meta.get("action") not in act:
        return False

    return True


def decide(kind: str, rel_path: str, **meta: Any) -> tuple[WriteAction, str]:
    """Evaluate policy. Returns (action, reason)."""
    rules = load_policy()["rules"]
    for rule in rules:
        if _match_rule(rule, kind, rel_path, **meta):
            return rule["action"], rule.get("reason", "")
    return "block", "no rule matched — default deny"


# ───────────────────────────────────────────────────────────────────
# Schema validation
# ───────────────────────────────────────────────────────────────────
FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)


def has_valid_frontmatter(content: str, required_fields: list[str] = ()) -> bool:
    m = FRONTMATTER_RE.match(content)
    if not m:
        return not required_fields
    try:
        fm = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return False
    return all(f in fm for f in required_fields)


def validate_schema(kind: str, rel_path: str, content: str) -> None:
    """Raise SchemaError if content doesn't meet expectations."""
    # Daily notes — accept anything, but warn if no frontmatter or h1
    if rel_path.startswith("Daily Notes/"):
        return
    # Task lists — require type+list+managed_by frontmatter for non-append writes
    if rel_path.startswith("Tasks/") and kind == "create":
        if not has_valid_frontmatter(content, ["type", "list", "managed_by"]):
            raise SchemaError(f"Tasks/* requires frontmatter: type, list, managed_by")
    # Project docs — must include the required_sections from doc_policy
    # (Per-project enforcement; here we just warn if there's no h1.)
    if rel_path.startswith("Projects/") and kind == "create":
        if not re.search(r"^#\s+", content, re.MULTILINE):
            raise SchemaError(f"Projects/* must have an H1 heading")


# ───────────────────────────────────────────────────────────────────
# Snapshots
# ───────────────────────────────────────────────────────────────────
def _snapshot(target: Path) -> Optional[str]:
    if not target.exists():
        return None
    day = dt.date.today().isoformat()
    snap_dir = SNAPSHOT_DIR / day
    snap_dir.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(target.read_bytes()).hexdigest()[:12]
    snap = snap_dir / f"{target.name}.{sha}.bak"
    if not snap.exists():
        shutil.copy2(target, snap)
    return str(snap)


# ───────────────────────────────────────────────────────────────────
# Audit
# ───────────────────────────────────────────────────────────────────
def _audit(action: str, path: str, decision: WriteAction, reason: str,
           bytes_written: int, snapshot: Optional[str], **extra: Any) -> str:
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    audit_id = str(uuid.uuid4())
    entry = {
        "audit_id": audit_id,
        "ts": dt.datetime.utcnow().isoformat() + "Z",
        "action": action,
        "path": path,
        "decision": decision,
        "reason": reason,
        "bytes_written": bytes_written,
        "snapshot": snapshot,
        **extra,
    }
    with open(AUDIT_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")
    return audit_id


# ───────────────────────────────────────────────────────────────────
# Public read
# ───────────────────────────────────────────────────────────────────
def read(rel_path: str) -> str:
    """Read a vault file. Read is always allowed if path is in the vault."""
    target = _resolve_in_vault(rel_path)
    if not target.exists():
        raise FileNotFoundError(rel_path)
    return target.read_text()


# ───────────────────────────────────────────────────────────────────
# Public write entry points
# ───────────────────────────────────────────────────────────────────
def append(rel_path: str, content: str, *, ensure_newline: bool = True,
           **meta: Any) -> WriteResult:
    """Append to a vault file. Creates if missing for daily notes / task inbox."""
    # `managed_by` is read from the target's own frontmatter and a caller-supplied
    # value is dropped, like delete()/move(): a rule gated on it must not be
    # satisfiable by an ad-hoc call asserting it.
    meta.pop("managed_by", None)
    target = _resolve_in_vault(rel_path)
    if target.is_file():
        owner = _frontmatter_fields(target.read_text()).get("managed_by")
        if owner:
            meta["managed_by"] = owner
    return _write("append", rel_path, content, ensure_newline=ensure_newline, **meta)


def daily_append(date: dt.date, *, section: str, body: str,
                 source: str = "chat") -> WriteResult:
    """Append a block to a section in a daily note, creating the section if needed."""
    rel = daily_note_path(date)
    try:
        content = read(rel)
    except FileNotFoundError:
        content = (
            "---\n"
            "type: daily-note\n"
            f"date: {date.isoformat()}\n"
            "managed_by: ai-butler\n"
            "---\n\n"
            f"# {date.strftime('%A, %B %d, %Y')}\n"
        )

    needle = f"## {section}"
    block = body.strip() + "\n"
    if needle not in content:
        new_content = content.rstrip() + f"\n\n{needle}\n{block}"
    else:
        lines = content.splitlines()
        out: list[str] = []
        inserted = False
        i = 0
        while i < len(lines):
            line = lines[i]
            out.append(line)
            if not inserted and line.strip() == needle:
                j = i + 1
                while j < len(lines) and not lines[j].startswith("## "):
                    out.append(lines[j])
                    j += 1
                if out and out[-1].strip():
                    out.append("")
                out.extend(block.rstrip().splitlines())
                inserted = True
                i = j
                continue
            i += 1
        new_content = "\n".join(out) + "\n"
    return edit(rel, new_content, source=source)


def create(rel_path: str, content: str, **meta: Any) -> WriteResult:
    return _write("create", rel_path, content, **meta)


def edit(rel_path: str, new_content: str, **meta: Any) -> WriteResult:
    return _write("edit", rel_path, new_content, **meta)


def _frontmatter_fields(content: str) -> dict:
    """Parse the YAML frontmatter block into a dict (empty if none/invalid)."""
    m = FRONTMATTER_RE.match(content)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1))
        return data if isinstance(data, dict) else {}
    except yaml.YAMLError:
        return {}


def delete(rel_path: str) -> WriteResult:
    """Delete a vault file — NARROWLY gated. Only butler-managed *stubs* may be
    deleted (frontmatter `managed_by: ai-butler` AND `type: research-queue`), and
    only where write.yaml allows the `delete` kind for the path. Keeps the vault's
    write-once invariant intact for everything else. Idempotent: a missing file is
    a no-op. Snapshots before removing (recoverable via the snapshot dir)."""
    target = _resolve_in_vault(rel_path)
    if not target.exists():
        return WriteResult(False, rel_path, "noop", 0, None,
                           _audit("delete", rel_path, "allow", "already absent", 0, None))

    content = target.read_text()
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
    # Guard (function level): refuse to delete anything that is not a butler-managed
    # research-queue stub — even before policy. Protects Boris's own notes.
    if managed_by != "ai-butler" or doc_type != "research-queue":
        raise PolicyError(
            f"delete refused: {rel_path} is not a butler-managed research-queue stub "
            f"(managed_by={managed_by!r}, type={doc_type!r})"
        )

    action, reason = decide("delete", rel_path, action="delete", managed_by=managed_by)
    if action != "allow":
        _audit("delete", rel_path, action, reason, 0, None, managed_by=managed_by)
        raise PolicyError(f"delete on {rel_path} not allowed: {reason}")

    snap = _snapshot(target)
    target.unlink()
    audit_id = _audit("delete", rel_path, action, reason, -len(content), snap,
                      managed_by=managed_by)
    return WriteResult(True, rel_path, action, -len(content), snap, audit_id)


def move(old_rel: str, new_rel: str, **meta: Any) -> WriteResult:
    """Move a butler-managed file inside the vault — NARROWLY gated, like delete().

    Exists so the research pipeline can archive its OWN superseded reports and
    file away completed To-Research stubs without ever gaining a general `edit`
    right over Research/** (the vault stays write-once for content; only the
    LOCATION of butler's own artifacts may change — see policies/write.yaml).

    Guards, in order:
      1. function level — the file's frontmatter must say `managed_by: ai-butler`.
         Boris's own notes can never be moved even if a policy glob would allow it.
      2. policy level — write.yaml must allow `kind: move` for BOTH the source and
         the destination path. Checking the destination too is what stops a file
         being "archived" into somewhere it could not have been created.
      3. no clobber — an existing destination is refused, never overwritten.

    Idempotent: if the source is gone but the destination already holds a file,
    the move is treated as already done (a re-run after a crash is safe).
    Snapshots the source before moving, so the content is recoverable.
    """
    # `reason` is a positional of _audit(), so a caller-supplied one would collide
    # with it inside **meta. Fold it into the audit reason instead of exploding.
    note = str(meta.pop("reason", "")).strip()
    src = _resolve_in_vault(old_rel)
    dst = _resolve_in_vault(new_rel)

    if not src.exists():
        if dst.exists():
            return WriteResult(True, new_rel, "noop", 0, None,
                               _audit("move", old_rel, "allow", "already moved", 0, None,
                                      new_path=new_rel, **meta))
        return WriteResult(False, old_rel, "noop", 0, None,
                           _audit("move", old_rel, "allow", "source absent", 0, None,
                                  new_path=new_rel, **meta))
    if not src.is_file():
        raise VaultPathError(f"move only supports files: {old_rel}")
    if dst.exists():
        raise PolicyError(f"move refused: destination already exists: {new_rel}")

    content = src.read_text(errors="ignore")
    fm = _frontmatter_fields(content)
    managed_by = fm.get("managed_by")
    if managed_by != "ai-butler":
        raise PolicyError(
            f"move refused: {old_rel} is not butler-managed (managed_by={managed_by!r})"
        )

    for path in (old_rel, new_rel):
        action, reason = decide("move", path, action="move", managed_by=managed_by)
        if action != "allow":
            _audit("move", path, action, reason, 0, None,
                   old_path=old_rel, new_path=new_rel, managed_by=managed_by, **meta)
            raise PolicyError(f"move involving {path} not allowed: {reason}")

    snap = _snapshot(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    audit_id = _audit("move", old_rel, "allow", f"{reason}: {note}" if note else reason,
                      0, snap, new_path=new_rel, managed_by=managed_by, **meta)
    return WriteResult(True, new_rel, "allow", 0, snap, audit_id)


def rename_project_folder(old_name: str, new_name: str, **meta: Any) -> WriteResult:
    """Rename a first-level Projects/<name> folder with snapshots and audit.

    This is intentionally narrow: it only supports project folders directly under
    Projects/. If the destination already exists, every source file must already
    exist there before the old folder is removed. That lets operators recover
    from a partially completed create-then-rename without unaudited deletes.
    """
    if "/" in old_name or "/" in new_name or old_name in ("", ".", "..") or new_name in ("", ".", ".."):
        raise VaultPathError("project names must be first-level folder names")

    old_rel = f"Projects/{old_name}"
    new_rel = f"Projects/{new_name}"
    old_target = _resolve_in_vault(old_rel)
    new_target = _resolve_in_vault(new_rel)

    if not old_target.exists():
        return WriteResult(False, old_rel, "allow", 0, None,
                           _audit("rename_project_folder", old_rel, "allow", "already absent", 0, None,
                                  new_path=new_rel, **meta))
    if not old_target.is_dir():
        raise VaultPathError(f"not a directory: {old_rel}")

    snapshots: list[str] = []
    byte_delta = 0
    source_files = [p for p in old_target.rglob("*") if p.is_file()]
    for path in source_files:
        snap = _snapshot(path)
        if snap:
            snapshots.append(snap)

    if new_target.exists():
        if not new_target.is_dir():
            raise VaultPathError(f"destination exists and is not a directory: {new_rel}")
        missing: list[str] = []
        for src in source_files:
            rel = src.relative_to(old_target)
            dst = new_target / rel
            if not dst.exists():
                missing.append(str(rel))
        if missing:
            raise PolicyError(
                f"destination already exists but is missing {len(missing)} files: "
                + ", ".join(missing[:5])
            )
        for src in sorted(source_files, reverse=True):
            byte_delta -= src.stat().st_size
            src.unlink()
        for directory in sorted([p for p in old_target.rglob("*") if p.is_dir()], reverse=True):
            directory.rmdir()
        old_target.rmdir()
        reason = "removed old project folder after verified destination copy"
    else:
        new_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(old_target), str(new_target))
        reason = "renamed project folder"

    audit_id = _audit(
        "rename_project_folder",
        old_rel,
        "allow",
        reason,
        byte_delta,
        snapshots[0] if snapshots else None,
        new_path=new_rel,
        snapshots=snapshots,
        files=len(source_files),
        **meta,
    )
    return WriteResult(True, old_rel, "allow", byte_delta, snapshots[0] if snapshots else None, audit_id)


def status_transition(task_id: str, old_status: str, new_status: str,
                      list_file: str) -> WriteResult:
    """Move a task between lists. list_file is the destination (e.g. "Tasks/Active.md")."""
    action, reason = decide(
        "status_transition", list_file,
        old_status=old_status, new_status=new_status,
    )
    audit_id = _audit(
        "status_transition", list_file, action, reason, 0, None,
        task_id=task_id, old_status=old_status, new_status=new_status,
    )
    if action == "block":
        raise PolicyError(f"status transition blocked: {old_status}->{new_status}")
    if action in ("confirm", "stage_then_confirm"):
        # Caller is responsible for prompting + re-invoking with confirmation.
        # Here we just mark the audit and return non-ok.
        return WriteResult(False, list_file, action, 0, None, audit_id)
    # `allow` — actual move is done by tasks.py
    return WriteResult(True, list_file, action, 0, None, audit_id)


# ───────────────────────────────────────────────────────────────────
# Staging
# ───────────────────────────────────────────────────────────────────
def stage(rel_path: str, content: str, *, reason: str = "", **meta: Any) -> StagedWrite:
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    staged_id = str(uuid.uuid4())[:8]
    safe_name = rel_path.replace("/", "__")
    sp = STAGING_DIR / f"{staged_id}.{safe_name}"
    sp.write_text(content)
    meta_file = STAGING_DIR / f"{staged_id}.meta.json"
    meta_file.write_text(json.dumps({
        "staged_id": staged_id,
        "target_path": rel_path,
        "kind": meta.get("kind", "create"),
        "created_at": dt.datetime.utcnow().isoformat() + "Z",
        "reason": reason,
        "extra": {k: v for k, v in meta.items() if k != "kind"},
    }, indent=2))
    return StagedWrite(
        staged_id=staged_id,
        target_path=rel_path,
        staging_path=str(sp),
        kind=meta.get("kind", "create"),
        created_at=dt.datetime.utcnow().isoformat() + "Z",
        reason=reason,
    )


def list_staged() -> list[StagedWrite]:
    out = []
    if not STAGING_DIR.exists():
        return out
    for meta_file in sorted(STAGING_DIR.glob("*.meta.json")):
        m = json.loads(meta_file.read_text())
        sp = STAGING_DIR / f"{m['staged_id']}.{m['target_path'].replace('/', '__')}"
        out.append(StagedWrite(
            staged_id=m["staged_id"],
            target_path=m["target_path"],
            staging_path=str(sp),
            kind=m["kind"],
            created_at=m["created_at"],
            reason=m["reason"],
        ))
    return out


def apply_staged(staged_id: str) -> WriteResult:
    """Apply a previously staged write (owner approval is implied by this call)."""
    meta_file = STAGING_DIR / f"{staged_id}.meta.json"
    if not meta_file.exists():
        raise FileNotFoundError(f"no staged write {staged_id}")
    m = json.loads(meta_file.read_text())
    sp = STAGING_DIR / f"{m['staged_id']}.{m['target_path'].replace('/', '__')}"
    content = sp.read_text()
    # Re-route through _write with the original kind but as "allow" decision
    # because the operator explicitly approved.
    return _write(m["kind"], m["target_path"], content, _force_allow=True,
                  approved_from_staged=staged_id)


# ───────────────────────────────────────────────────────────────────
# Core writer
# ───────────────────────────────────────────────────────────────────
def _write(kind: str, rel_path: str, content: str, *,
           ensure_newline: bool = False,
           _force_allow: bool = False,
           **meta: Any) -> WriteResult:
    if not _force_allow and not _APPLYING and core_switched():
        return _via_core(kind, rel_path, content, ensure_newline, meta)
    target = _resolve_in_vault(rel_path)

    # Policy check
    if _force_allow:
        action, reason = "allow", "owner-approved staged write"
    else:
        action, reason = decide(kind, rel_path, **meta)

    if action == "block":
        audit_id = _audit(kind, rel_path, action, reason, 0, None, **meta)
        raise PolicyError(f"{kind} on {rel_path} blocked: {reason}")

    if action in ("confirm", "stage_then_confirm"):
        staged = stage(rel_path, content, reason=reason, kind=kind, **meta)
        audit_id = _audit(kind, rel_path, action, reason, 0, None,
                          staged_id=staged.staged_id, **meta)
        return WriteResult(False, rel_path, action, 0, None, audit_id)

    # Schema validation
    validate_schema(kind, rel_path, content)

    # Snapshot
    snap = _snapshot(target)

    # Write
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind == "append":
        existing = target.read_text() if target.exists() else ""
        if ensure_newline and existing and not existing.endswith("\n"):
            existing += "\n"
        new = existing + content
        if ensure_newline and not new.endswith("\n"):
            new += "\n"
        target.write_text(new)
        delta = len(content)
    else:
        target.write_text(content)
        delta = len(content)

    audit_id = _audit(kind, rel_path, action, reason, delta, snap, **meta)
    return WriteResult(True, rel_path, action, delta, snap, audit_id)


# ───────────────────────────────────────────────────────────────────
# CLI for ad-hoc use:  python3 -m lib.vault read "Daily Notes/2026-05-26.md"
# ───────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    cmd = sys.argv[1]
    if cmd == "read":
        print(read(sys.argv[2]), end="")
    elif cmd == "decide":
        a, r = decide(sys.argv[2], sys.argv[3])
        print(f"action={a}\nreason={r}")
    elif cmd == "list-staged":
        for s in list_staged():
            print(f"{s.staged_id}\t{s.target_path}\t{s.kind}\t{s.reason}")
    elif cmd == "apply":
        r = apply_staged(sys.argv[2])
        print(json.dumps(dataclasses.asdict(r), indent=2))
    elif cmd == "daily-path":
        print(daily_note_path())
    elif cmd == "core-apply":
        operation = sys.argv[sys.argv.index("--operation") + 1] if "--operation" in sys.argv else None
        try:
            r = core_apply(sys.argv[2], sys.argv[3], operation)
        except (PolicyError, SchemaError, VaultPathError) as e:
            sys.stderr.write(f"{type(e).__name__}: {e}\n"); sys.exit(1)
        print(json.dumps(dataclasses.asdict(r)))
    elif cmd == "core-check":
        print(json.dumps(core_check(sys.argv[2], sys.argv[3])))
    else:
        sys.stderr.write(f"unknown command: {cmd}\n")
        sys.exit(2)
