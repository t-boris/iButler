"""Task Manager — capture, list, move, and review tasks.

Tasks are stored as Markdown checkboxes in Tasks/{Inbox,Active,Waiting,Done}.md.
Each task has a stable UUID stored in an HTML comment so it survives moves.

Format:
    - [ ] {title}  <!--id:{uuid} project:{project-id} captured:{YYYY-MM-DD} due:{YYYY-MM-DD?}-->

All writes go through lib.vault (the Obsidian Write Adapter).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import uuid
from dataclasses import dataclass, asdict
from typing import Optional

from lib import vault

INBOX = "Tasks/Inbox.md"
ACTIVE = "Tasks/Active.md"
WAITING = "Tasks/Waiting.md"
DONE = "Tasks/Done.md"

LIST_FILES = {
    "captured": INBOX,
    "triaged": INBOX,
    "scheduled": ACTIVE,
    "in_progress": ACTIVE,
    "review": ACTIVE,
    "waiting": WAITING,
    "done": DONE,
    "dropped": DONE,
}

TASK_LINE_RE = re.compile(
    r"^- \[(?P<check>[ x])\] (?P<title>.*?)\s+<!--"
    r"id:(?P<id>[a-f0-9-]+)"
    r"(?: project:(?P<project>[a-z0-9-]+))?"
    r"(?: captured:(?P<captured>\d{4}-\d{2}-\d{2}))?"
    r"(?: due:(?P<due>\d{4}-\d{2}-\d{2}))?"
    r"(?: status:(?P<status>[a-z_]+))?"
    r"-->\s*$"
)


@dataclass
class Task:
    id: str
    title: str
    project: Optional[str]
    captured: str
    due: Optional[str]
    status: str
    list_file: str
    line_no: int  # 1-based, within the file
    checked: bool


def _format_line(t: Task) -> str:
    check = "x" if t.checked else " "
    meta = f"id:{t.id}"
    if t.project:
        meta += f" project:{t.project}"
    meta += f" captured:{t.captured}"
    if t.due:
        meta += f" due:{t.due}"
    meta += f" status:{t.status}"
    return f"- [{check}] {t.title}  <!--{meta}-->"


def capture(title: str, *, project: Optional[str] = None, due: Optional[str] = None,
            source: str = "chat") -> Task:
    """Capture a new task into Tasks/Inbox.md and mirror into today's daily note."""
    t = Task(
        id=str(uuid.uuid4()),
        title=title.strip(),
        project=project,
        captured=dt.date.today().isoformat(),
        due=due,
        status="captured",
        list_file=INBOX,
        line_no=0,
        checked=False,
    )
    vault.append(INBOX, _format_line(t) + "\n", source=source)
    # Mirror under "Tasks captured" section of today's daily note (creates note if missing)
    from lib.daily import append_event, ensure_today
    ensure_today()
    append_event(f"Captured: {t.title} <!--task-ref:{t.id}-->",
                 section="Tasks captured", source=source)
    return t


def list_tasks(list_file: str = INBOX) -> list[Task]:
    """Return all tasks in a given list file."""
    try:
        content = vault.read(list_file)
    except (FileNotFoundError, OSError):
        return []
    out = []
    for i, line in enumerate(content.splitlines(), start=1):
        m = TASK_LINE_RE.match(line)
        if not m:
            continue
        out.append(Task(
            id=m["id"],
            title=m["title"],
            project=m["project"],
            captured=m["captured"] or "",
            due=m["due"],
            status=m["status"] or "captured",
            list_file=list_file,
            line_no=i,
            checked=m["check"] == "x",
        ))
    return out


def find(task_id: str) -> Optional[Task]:
    for f in (INBOX, ACTIVE, WAITING, DONE):
        for t in list_tasks(f):
            if t.id == task_id:
                return t
    return None


def transition(task_id: str, new_status: str) -> Task:
    """Move a task to a new status. Re-routes between list files if needed."""
    cur = find(task_id)
    if cur is None:
        raise ValueError(f"no such task: {task_id}")
    if new_status not in LIST_FILES:
        raise ValueError(f"unknown status: {new_status}")

    # Policy check via vault.status_transition
    target_file = LIST_FILES[new_status]
    res = vault.status_transition(
        task_id=task_id,
        old_status=cur.status,
        new_status=new_status,
        list_file=target_file,
    )
    if not res.ok:
        raise vault.PolicyError(
            f"status transition {cur.status}->{new_status} requires confirmation "
            f"(audit_id={res.audit_id})"
        )

    # Remove from current file
    content = vault.read(cur.list_file)
    new_lines = [l for i, l in enumerate(content.splitlines(), start=1) if i != cur.line_no]
    vault._write("edit", cur.list_file, "\n".join(new_lines) + "\n",
                 _force_allow=True, kind_override="task-move-out")

    # Update task and write to new file
    cur.status = new_status
    cur.list_file = target_file
    cur.checked = new_status in ("done", "dropped")
    vault.append(target_file, _format_line(cur) + "\n", source="task-move-in")
    return cur


def review_due(today: Optional[dt.date] = None) -> dict:
    """Return tasks grouped by urgency for daily review."""
    today = today or dt.date.today()
    buckets = {"overdue": [], "today": [], "soon": [], "later": [], "no_date": []}
    for f in (INBOX, ACTIVE, WAITING):
        for t in list_tasks(f):
            if not t.due:
                buckets["no_date"].append(t)
                continue
            d = dt.date.fromisoformat(t.due)
            if d < today:
                buckets["overdue"].append(t)
            elif d == today:
                buckets["today"].append(t)
            elif (d - today).days <= 3:
                buckets["soon"].append(t)
            else:
                buckets["later"].append(t)
    return buckets


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    cmd = sys.argv[1]
    if cmd == "capture":
        title = " ".join(sys.argv[2:])
        t = capture(title)
        print(json.dumps(asdict(t), indent=2))
    elif cmd == "list":
        f = sys.argv[2] if len(sys.argv) > 2 else INBOX
        for t in list_tasks(f):
            print(f"{t.id[:8]}  [{t.status:12}]  {t.title}")
    elif cmd == "transition":
        t = transition(sys.argv[2], sys.argv[3])
        print(json.dumps(asdict(t), indent=2))
    elif cmd == "review":
        buckets = review_due()
        for name, ts in buckets.items():
            print(f"\n## {name} ({len(ts)})")
            for t in ts:
                print(f"  {t.id[:8]}  {t.title}  (due: {t.due or '-'})")
    else:
        sys.stderr.write(f"unknown command: {cmd}\n")
        sys.exit(2)
