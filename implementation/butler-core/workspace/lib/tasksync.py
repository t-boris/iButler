"""Task Sync engine — Todoist is the master; the vault is a read-only mirror.

Responsibilities:
  * pull(): fetch Todoist state, normalize it, write the JSON cache + rebuild the
    Markdown mirror (Tasks/Inbox|Active|Waiting|Done.md) through lib.vault.
  * push helpers: add/update/complete/reopen/delete/move/comment — call Todoist,
    then refresh the mirror.
  * resolve helpers: project/label name → id (create-if-asked).
  * migrate(): one-time import of legacy vault tasks into Todoist (idempotent).

State files (workspace, not vault):
  state/todoist-cache.json   normalized task list + last_pull (fast/offline reads)
  state/todoist-map.json     id mapping + sync metadata (idempotency, migration link)

Bucket mapping (mirror view; resolved in design.md §3.4), priority order:
  done    — completed within the last 7 days
  waiting — open task carrying label `butler-waiting`        (overrides due)
  active  — open task with a due date OR label `butler-active`
  inbox   — any other open task
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any, Optional

from lib import todoist, vault


# ───────────────────────────────────────────────────────────────────
# butler-core path (W4): every Todoist write is a core operation while the
# `todoist` scenario is switched on. The core runs each write as a Sync command
# whose uuid Todoist never executes twice, reconciles unknown outcomes and asks
# Boris before a delete or a bulk import. With the switch off (or no core
# installed) the direct calls below run unchanged.
# ───────────────────────────────────────────────────────────────────
class CoreRefused(RuntimeError):
    """butler-core did not complete the write; the message says what happened and nothing was repeated."""


def _core():
    try:
        from lib import butler_core_client
    except ImportError:
        return None
    return butler_core_client


def core_switched() -> bool:
    core = _core()
    return bool(core and core.switched("todoist"))


def guarded(fn, *args, **kwargs):
    """CLI entry: a core refusal is reported as one line and exit 3, never as a traceback."""
    try:
        return fn(*args, **kwargs)
    except CoreRefused as error:
        import sys
        print(f"butler-core: {error}", file=sys.stderr)
        raise SystemExit(3)


def _core_write(kind: str, params: dict, *, target: str = "todoist:inbox", key: Optional[str] = None) -> dict:
    """Run one Todoist write through butler-core and return its result (the task id for a create)."""
    import uuid
    core = _core()
    key = key or f"todoist:{kind.split('.')[1]}:{uuid.uuid4().hex[:12]}"
    try:
        op = core.Client().execute(kind, "butler", target, params, key, principal="agent:butler", timeout=90)
    except core.CoreUnavailable:
        raise CoreRefused("butler-core недоступно — ничего не записано, повторите позже") from None
    except core.CoreError as error:
        raise CoreRefused(f"butler-core отказало: {error.code}: {error.message}") from None
    state = op.get("state")
    if state == "succeeded":
        return op.get("result") or {}
    if state == "awaiting_approval":
        raise CoreRefused(f"нужно подтверждение Бориса: запрос отправлен ему в Telegram "
                          f"(операция {op['id']}, код {op.get('review_code')}); после «подтверждаю» действие выполнится само")
    if state in ("requested", "dispatching", "running"):
        raise CoreRefused(f"операция {op['id']} ещё выполняется в butler-core; не повторяйте команду")
    raise CoreRefused(f"операция {op['id']}: {state} — {op.get('reason') or 'без причины'}")

def _utcnow_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f') + 'Z'


WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
STATE = WORKSPACE / "state"
CACHE_FILE = STATE / "todoist-cache.json"
MAP_FILE = STATE / "todoist-map.json"

# Mirror files (vault-relative — written through lib.vault)
MIRROR = {
    "inbox": "Tasks/Inbox.md",
    "active": "Tasks/Active.md",
    "waiting": "Tasks/Waiting.md",
    "done": "Tasks/Done.md",
}

WAITING_LABEL = "butler-waiting"
ACTIVE_LABEL = "butler-active"
DONE_WINDOW_DAYS = 7


# ───────────────────────────────────────────────────────────────────
# State load/save
# ───────────────────────────────────────────────────────────────────
def _load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            return default
    return default


def _save_json(path: Path, obj: Any) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2))
    tmp.replace(path)  # atomic


def load_cache() -> dict:
    return _load_json(CACHE_FILE, {"last_pull": None, "tasks": []})


def load_map() -> dict:
    return _load_json(MAP_FILE, {"version": 1, "last_pull": None,
                                 "tasks": {}, "projects": {}, "labels": {}})


# ───────────────────────────────────────────────────────────────────
# Normalization + bucketing
# ───────────────────────────────────────────────────────────────────
def _due_date(task: dict) -> Optional[str]:
    """Return the YYYY-MM-DD portion of a task's due, or None."""
    due = task.get("due")
    if not due:
        return None
    d = due.get("date") or ""
    return d[:10] if d else None


def _slug(name: str) -> str:
    """Space-free project token for the Markdown mirror's KV meta."""
    return re.sub(r"\s+", "-", name.strip()) if name else ""


def normalize(task: dict, proj_names: dict[str, str], *, done: bool = False) -> dict:
    labels = task.get("labels") or []
    return {
        "id": str(task.get("id")),
        "content": task.get("content", "").strip(),
        "project_id": task.get("project_id"),
        "project": proj_names.get(task.get("project_id"), ""),
        "section_id": task.get("section_id"),
        "parent_id": task.get("parent_id"),
        "due": _due_date(task),
        "due_string": (task.get("due") or {}).get("string") if task.get("due") else None,
        "recurring": bool((task.get("due") or {}).get("is_recurring")) if task.get("due") else False,
        "priority": task.get("priority", 1),
        "labels": labels,
        "done": done,
    }


def bucket_of(t: dict) -> str:
    if t.get("done"):
        return "done"
    labels = t.get("labels") or []
    if WAITING_LABEL in labels:
        return "waiting"
    if t.get("due") or ACTIVE_LABEL in labels:
        return "active"
    return "inbox"


# ───────────────────────────────────────────────────────────────────
# Pull / reconcile
# ───────────────────────────────────────────────────────────────────
def pull() -> dict:
    """Fetch Todoist → normalized cache + Markdown mirror. Idempotent full reconcile.
    Returns a summary dict. Raises todoist.TodoistError on network/API failure
    WITHOUT touching the existing cache/mirror (so a failed pull is safe)."""
    projects = todoist.get_projects()
    proj_names = {str(p["id"]): p.get("name", "") for p in projects}

    active = todoist.get_tasks()
    today = dt.date.today()
    since = (today - dt.timedelta(days=DONE_WINDOW_DAYS)).isoformat() + "T00:00:00Z"
    until = today.isoformat() + "T23:59:59Z"
    try:
        completed = todoist.get_completed(since, until)
    except todoist.TodoistError:
        completed = []  # completed endpoint is best-effort; never fail the whole pull

    norm = [normalize(t, proj_names, done=False) for t in active]
    norm += [normalize(t, proj_names, done=True) for t in completed]
    for t in norm:
        t["bucket"] = bucket_of(t)

    # Only NOW that all network calls succeeded do we write local state (atomicity).
    cache = {"last_pull": _utcnow_iso(), "tasks": norm}
    _save_json(CACHE_FILE, cache)

    _update_map(norm, proj_names, projects)
    _render_mirror(norm)

    counts = {b: sum(1 for t in norm if t["bucket"] == b) for b in MIRROR}
    return {"pulled": len(norm), "counts": counts, "last_pull": cache["last_pull"]}


def _update_map(norm: list[dict], proj_names: dict, projects: list[dict]) -> None:
    m = load_map()
    live_ids = set()
    for t in norm:
        live_ids.add(t["id"])
        prev = m["tasks"].get(t["id"], {})
        m["tasks"][t["id"]] = {
            "vault_uuid": prev.get("vault_uuid"),
            "content": t["content"],
            "project_id": t["project_id"],
            "bucket": t["bucket"],
            "updated_at": _utcnow_iso(),
        }
    # Drop tasks no longer present in Todoist (deleted externally), but keep any with
    # a vault_uuid link until migration is confirmed (so the link survives a transient).
    for tid in list(m["tasks"].keys()):
        if tid not in live_ids and not m["tasks"][tid].get("vault_uuid"):
            del m["tasks"][tid]
    m["projects"] = {p.get("name", ""): str(p["id"]) for p in projects}
    m["last_pull"] = _utcnow_iso()
    _save_json(MAP_FILE, m)


# ───────────────────────────────────────────────────────────────────
# Mirror rendering (read-only vault artifact)
# ───────────────────────────────────────────────────────────────────
_MIRROR_HEADER = (
    "---\n"
    "type: task-list\n"
    "list: {list}\n"
    "managed_by: todoist-mirror\n"
    "source_of_truth: todoist\n"
    "readonly: true\n"
    "generated: {ts}\n"
    "---\n\n"
    "# {title}\n\n"
    "> READ-ONLY mirror of Todoist. Do not edit here — changes are overwritten on every\n"
    "> sync. Manage tasks via the butler or the Todoist app.\n\n"
)

_BUCKET_TITLE = {
    "inbox": "Task Inbox (unscheduled)",
    "active": "Active (scheduled / in progress)",
    "waiting": "Waiting",
    "done": "Done (last 7 days)",
}


def _format_line(t: dict) -> str:
    check = "x" if t.get("done") else " "
    meta = f"id:{t['id']}"
    if t.get("project"):
        meta += f" project:{_slug(t['project'])}"
    if t.get("due"):
        meta += f" due:{t['due']}"
    meta += f" priority:p{t.get('priority', 1)}"
    meta += f" status:{t['bucket']}"
    return f"- [{check}] {t['content']}  <!--{meta}-->"


def _render_mirror(norm: list[dict]) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    for bucket, rel in MIRROR.items():
        rows = [t for t in norm if t["bucket"] == bucket]
        # Sort: due date first (none last), then content
        rows.sort(key=lambda t: (t.get("due") or "9999-99-99", t["content"].lower()))
        body = _MIRROR_HEADER.format(list=bucket, ts=ts, title=_BUCKET_TITLE[bucket])
        if rows:
            body += "\n".join(_format_line(t) for t in rows) + "\n"
        else:
            body += "_(none)_\n"
        vault.edit(rel, body, source="todoist-mirror")


# ───────────────────────────────────────────────────────────────────
# Resolve helpers
# ───────────────────────────────────────────────────────────────────
def resolve_project(name: Optional[str], *, create: bool = False) -> Optional[str]:
    """Project name → id. Case-insensitive. create=True makes it if missing."""
    if not name:
        return None
    projects = todoist.get_projects()
    for p in projects:
        if p.get("name", "").lower() == name.lower():
            return str(p["id"])
    if create:
        return str(todoist.create_project(name)["id"])
    return None


def _ensure_label(name: str) -> None:
    """Create a label if it doesn't exist (labels are referenced by name on tasks)."""
    existing = {l.get("name", "") for l in todoist.get_labels()}
    if name not in existing:
        todoist.create_label(name)


# ───────────────────────────────────────────────────────────────────
# Push helpers (each refreshes the mirror after the write)
# ───────────────────────────────────────────────────────────────────
def add_task(content: str, *, project: Optional[str] = None, due: Optional[str] = None,
             priority: Optional[int] = None, parent_id: Optional[str] = None,
             labels: Optional[list[str]] = None, create_project: bool = False) -> dict:
    pid = resolve_project(project, create=create_project) if project else None
    if project and pid is None:
        raise ValueError(f"project '{project}' not found (say 'create project {project}' first)")
    if core_switched():
        result = _core_write("todoist.create", {"content": content, "project_id": pid, "due_string": due,
                                                "priority": priority, "parent_id": parent_id, "labels": labels},
                             target=f"todoist:project:{pid}" if pid else "todoist:inbox")
        task = todoist.get_task(result["id"])
    else:
        task = todoist.create_task(content, project_id=pid, due_string=due,
                                   priority=priority, parent_id=parent_id, labels=labels)
    pull()
    return task


def complete(task_id: str) -> None:
    if core_switched():
        _core_write("todoist.close", {"task_id": task_id}, target=f"todoist:task:{task_id}")
    else:
        todoist.close_task(task_id)
    pull()


def reopen(task_id: str) -> None:
    if core_switched():
        _core_write("todoist.reopen", {"task_id": task_id}, target=f"todoist:task:{task_id}")
    else:
        todoist.reopen_task(task_id)
    pull()


def delete(task_id: str) -> None:
    if core_switched():
        # Irreversible: the core asks Boris first and performs the delete after his approval.
        _core_write("todoist.delete", {"task_id": task_id}, target=f"todoist:task:{task_id}",
                    key=f"todoist:delete:{task_id}")
    else:
        todoist.delete_task(task_id)
    pull()


def update(task_id: str, **fields: Any) -> dict:
    if core_switched():
        _core_write("todoist.update", {"task_id": task_id, **{k: v for k, v in fields.items() if v is not None}},
                    target=f"todoist:task:{task_id}")
        task = todoist.get_task(task_id)
    else:
        task = todoist.update_task(task_id, **fields)
    pull()
    return task


def comment(task_id: str, text: str) -> dict:
    if core_switched():
        return _core_write("todoist.comment", {"task_id": task_id, "content": text}, target=f"todoist:task:{task_id}")
    c = todoist.add_comment(task_id, text)
    return c


def move_bucket(task_id: str, bucket: str) -> dict:
    """Move a task to active/waiting/inbox by managing the butler workflow labels.
    Note: a task with a due date is 'active' unless explicitly moved to 'waiting'."""
    if bucket not in ("active", "waiting", "inbox"):
        raise ValueError(f"bad bucket: {bucket} (use active|waiting|inbox)")
    t = todoist.get_task(task_id)
    labels = [l for l in (t.get("labels") or []) if l not in (WAITING_LABEL, ACTIVE_LABEL)]
    if bucket == "waiting":
        _ensure_label(WAITING_LABEL)
        labels.append(WAITING_LABEL)
    elif bucket == "active":
        _ensure_label(ACTIVE_LABEL)
        labels.append(ACTIVE_LABEL)
    # inbox → leave both off
    if core_switched():
        _core_write("todoist.update", {"task_id": task_id, "labels": labels}, target=f"todoist:task:{task_id}")
        task = todoist.get_task(task_id)
    else:
        task = todoist.update_task(task_id, labels=labels)
    pull()
    return task


# ───────────────────────────────────────────────────────────────────
# Read helpers for CLI (cache-backed, no network)
# ───────────────────────────────────────────────────────────────────
def cached_tasks(bucket: Optional[str] = None) -> list[dict]:
    tasks = load_cache().get("tasks", [])
    if bucket:
        return [t for t in tasks if t.get("bucket") == bucket]
    return tasks


def find_by_prefix(prefix: str) -> list[dict]:
    """Match cached tasks by id prefix OR case-insensitive content substring."""
    tasks = load_cache().get("tasks", [])
    by_id = [t for t in tasks if t["id"].startswith(prefix)]
    if by_id:
        return by_id
    p = prefix.lower()
    return [t for t in tasks if p in t["content"].lower()]


def review() -> dict:
    """Open tasks grouped by urgency (mirrors lib.tasks.review_due, from cache)."""
    today = dt.date.today()
    buckets = {"overdue": [], "today": [], "soon": [], "later": [], "no_date": []}
    for t in load_cache().get("tasks", []):
        if t.get("done"):
            continue
        due = t.get("due")
        if not due:
            buckets["no_date"].append(t)
            continue
        try:
            d = dt.date.fromisoformat(due)
        except ValueError:
            buckets["no_date"].append(t)
            continue
        if d < today:
            buckets["overdue"].append(t)
        elif d == today:
            buckets["today"].append(t)
        elif (d - today).days <= 3:
            buckets["soon"].append(t)
        else:
            buckets["later"].append(t)
    return buckets


# ───────────────────────────────────────────────────────────────────
# Migration (one-time, idempotent) — Phase 3
# ───────────────────────────────────────────────────────────────────
def _legacy_vault_tasks() -> list:
    """Read pre-cutover vault tasks via the original parser, if any remain."""
    try:
        from lib import tasks as legacy
    except Exception:
        return []
    out = []
    for f in (legacy.INBOX, legacy.ACTIVE, legacy.WAITING):
        try:
            out.extend(legacy.list_tasks(f))
        except Exception:
            pass
    return out


def migrate(*, dry_run: bool = True) -> dict:
    """Import legacy vault tasks into Todoist exactly once.

    Idempotent: a legacy task whose vault uuid already appears in the map (linked to a
    Todoist id) is skipped. Produces a report. With dry_run=True nothing is written to
    Todoist — the report shows what WOULD be imported.
    """
    m = load_map()
    linked_uuids = {info.get("vault_uuid") for info in m["tasks"].values()
                    if info.get("vault_uuid")}
    legacy = _legacy_vault_tasks()
    plan, skipped = [], []
    for t in legacy:
        if t.id in linked_uuids:
            skipped.append({"uuid": t.id, "title": t.title, "reason": "already linked"})
            continue
        plan.append({"uuid": t.id, "title": t.title,
                     "project": t.project, "due": t.due})

    imported = []
    if not dry_run and plan and core_switched():
        # One approval-gated bulk import; the same plan always maps to the same operation,
        # so re-running after Boris approved links the created tasks instead of importing again.
        import hashlib
        items = []
        for item in plan:
            pid = resolve_project(item["project"]) if item["project"] else None
            items.append({"content": item["title"], "project_id": pid, "due_string": item["due"]})
        digest = hashlib.sha256("\n".join(sorted(it["uuid"] for it in plan)).encode()).hexdigest()[:16]
        result = _core_write("todoist.import", {"items": items}, target="todoist:inbox", key=f"todoist:import:{digest}")
        for item, tid in zip(plan, result.get("ids", [])):
            m = load_map()
            m["tasks"].setdefault(tid, {})
            m["tasks"][tid].update({"vault_uuid": item["uuid"], "content": item["title"]})
            _save_json(MAP_FILE, m)
            imported.append({"uuid": item["uuid"], "todoist_id": tid, "title": item["title"]})
    elif not dry_run:
        for item in plan:
            pid = resolve_project(item["project"], create=bool(item["project"])) \
                if item["project"] else None
            task = todoist.create_task(item["title"], project_id=pid,
                                       due_string=item["due"])
            tid = str(task["id"])
            m = load_map()
            m["tasks"].setdefault(tid, {})
            m["tasks"][tid].update({"vault_uuid": item["uuid"], "content": item["title"]})
            _save_json(MAP_FILE, m)
            imported.append({"uuid": item["uuid"], "todoist_id": tid,
                             "title": item["title"]})

    report = {"dry_run": dry_run, "legacy_count": len(legacy),
              "would_import": plan, "skipped": skipped, "imported": imported}
    _write_migration_report(report)
    return report


def _write_migration_report(report: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    lines = ["# Todoist migration report",
             f"- mode: {'DRY-RUN' if report['dry_run'] else 'APPLIED'}",
             f"- legacy vault tasks found: {report['legacy_count']}",
             f"- to import: {len(report['would_import'])}",
             f"- skipped (already linked): {len(report['skipped'])}",
             f"- imported: {len(report['imported'])}", ""]
    if report["would_import"]:
        lines.append("## Would import" if report["dry_run"] else "## Imported")
        for it in report["would_import"]:
            lines.append(f"- {it['title']}  (project={it.get('project') or '-'}, "
                         f"due={it.get('due') or '-'})")
        lines.append("")
    if report["skipped"]:
        lines.append("## Skipped")
        for it in report["skipped"]:
            lines.append(f"- {it['title']}  ({it['reason']})")
    (STATE / "todoist-migration-report.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "pull"
    if cmd == "pull":
        print(json.dumps(pull(), indent=2))
    elif cmd == "review":
        for name, ts in review().items():
            print(f"\n## {name} ({len(ts)})")
            for t in ts:
                print(f"  {t['id'][:8]}  {t['content']}  (due {t.get('due') or '-'})")
    elif cmd == "migrate":
        dry = "--apply" not in sys.argv
        print(json.dumps(guarded(migrate, dry_run=dry), indent=2))
    else:
        print(f"unknown: {cmd} (use pull|review|migrate)", file=sys.stderr)
        sys.exit(2)
