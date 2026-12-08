"""Todoist API client — thin, dependency-free wrapper over the unified API v1.

Base:  https://api.todoist.com/api/v1
Auth:  Authorization: Bearer $TODOIST_API_TOKEN  (read from env or ~/.openclaw/.env)

This module is PURE transport: auth, pagination, retry/backoff, and error mapping.
It contains no task/business logic — that lives in lib.tasksync.

The token is never logged, printed, or included in any exception text.

Priority convention (Todoist): 1 = lowest (default), 4 = highest.
Recurring due dates are handled server-side via `due_string` (e.g. "every Monday").
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

API_BASE = "https://api.todoist.com/api/v1"
ENV_FILE = Path.home() / ".openclaw" / ".env"
TOKEN_VAR = "TODOIST_API_TOKEN"

# Retry policy
_MAX_RETRIES = 5
_BACKOFF_BASE = 1.0  # seconds; grows 1,2,4,8,16 (capped), honoring Retry-After when present


class TodoistError(Exception):
    """Any Todoist API failure. Carries HTTP status; never contains the token."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


# ───────────────────────────────────────────────────────────────────
# Token
# ───────────────────────────────────────────────────────────────────
def _read_token() -> str:
    """Token from process env first, else parsed from ~/.openclaw/.env.

    The gateway/codex shells do not always export the env, so fall back to the
    file the same way bin/butler-send-tasks reads BUTLER_BOT_TOKEN.
    """
    tok = os.environ.get(TOKEN_VAR)
    if tok:
        return tok.strip()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line.startswith(f"{TOKEN_VAR}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise TodoistError(
        f"{TOKEN_VAR} not found in environment or {ENV_FILE}. "
        "Add it to ~/.openclaw/.env (Todoist → Settings → Integrations → Developer)."
    )


# ───────────────────────────────────────────────────────────────────
# Low-level request with retry/backoff
# ───────────────────────────────────────────────────────────────────
def _request(method: str, path: str, *, params: Optional[dict] = None,
             body: Optional[dict] = None) -> Any:
    """Perform one API call (with retries). Returns parsed JSON, or None for 204."""
    url = f"{API_BASE}{path}"
    if params:
        # drop None values so callers can pass optional params freely
        clean = {k: v for k, v in params.items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean, doseq=True)

    data = None
    headers = {"Authorization": f"Bearer {_read_token()}"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    last_err: Optional[Exception] = None
    for attempt in range(_MAX_RETRIES):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                if resp.status == 204 or not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            status = e.code
            # 429 / 5xx → back off and retry; everything else → fail fast
            if status == 429 or 500 <= status < 600:
                retry_after = e.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() \
                    else min(_BACKOFF_BASE * (2 ** attempt), 30.0)
                last_err = TodoistError(f"HTTP {status} on {method} {path}", status)
                if attempt < _MAX_RETRIES - 1:
                    time.sleep(delay)
                    continue
                raise last_err
            # Read a short error body for context, but never echo headers/token
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise TodoistError(f"HTTP {status} on {method} {path}: {detail}", status)
        except urllib.error.URLError as e:
            last_err = TodoistError(f"network error on {method} {path}: {e.reason}")
            if attempt < _MAX_RETRIES - 1:
                time.sleep(min(_BACKOFF_BASE * (2 ** attempt), 30.0))
                continue
            raise last_err
    # Should be unreachable
    raise last_err or TodoistError(f"request failed: {method} {path}")


def _get_all(path: str, *, params: Optional[dict] = None) -> list[dict]:
    """GET a collection, transparently following cursor pagination.

    Robust to both response shapes:
      * bare list  (older REST style)
      * {"results": [...], "next_cursor": "..."}  (unified API v1)
    """
    params = dict(params or {})
    out: list[dict] = []
    cursor: Optional[str] = None
    while True:
        if cursor:
            params["cursor"] = cursor
        page = _request("GET", path, params=params)
        if isinstance(page, list):
            out.extend(page)
            break
        if isinstance(page, dict):
            results = page.get("results", page.get("items", []))
            out.extend(results)
            cursor = page.get("next_cursor")
            if not cursor:
                break
        else:
            break
    return out


# ───────────────────────────────────────────────────────────────────
# Tasks
# ───────────────────────────────────────────────────────────────────
def get_tasks(*, project_id: Optional[str] = None, section_id: Optional[str] = None,
              label: Optional[str] = None) -> list[dict]:
    """All active (non-completed) tasks, optionally filtered."""
    return _get_all("/tasks", params={
        "project_id": project_id, "section_id": section_id, "label": label,
    })


def get_task(task_id: str) -> dict:
    return _request("GET", f"/tasks/{task_id}")


def create_task(content: str, *, description: Optional[str] = None,
                project_id: Optional[str] = None, section_id: Optional[str] = None,
                parent_id: Optional[str] = None, due_string: Optional[str] = None,
                priority: Optional[int] = None,
                labels: Optional[list[str]] = None) -> dict:
    """Create a task. `due_string` accepts natural language incl. recurring."""
    body: dict[str, Any] = {"content": content}
    if description is not None:
        body["description"] = description
    if project_id is not None:
        body["project_id"] = project_id
    if section_id is not None:
        body["section_id"] = section_id
    if parent_id is not None:
        body["parent_id"] = parent_id
    if due_string is not None:
        body["due_string"] = due_string
    if priority is not None:
        body["priority"] = priority
    if labels is not None:
        body["labels"] = labels
    return _request("POST", "/tasks", body=body)


def update_task(task_id: str, **fields: Any) -> dict:
    """Update a task. Accepts content/description/due_string/priority/labels/etc.
    Pass labels=[...] to replace the full label set (used for workflow buckets)."""
    body = {k: v for k, v in fields.items() if v is not None}
    return _request("POST", f"/tasks/{task_id}", body=body)


def close_task(task_id: str) -> None:
    """Mark complete (recurring tasks advance to next occurrence server-side)."""
    _request("POST", f"/tasks/{task_id}/close")


def reopen_task(task_id: str) -> None:
    _request("POST", f"/tasks/{task_id}/reopen")


def delete_task(task_id: str) -> None:
    _request("DELETE", f"/tasks/{task_id}")


def get_completed(since: str, until: str) -> list[dict]:
    """Completed tasks by completion date. `since`/`until` are RFC3339 datetimes
    (e.g. '2026-06-17T00:00:00Z'). Returns the recent-window done items."""
    return _get_all("/tasks/completed/by_completion_date",
                    params={"since": since, "until": until})


# ───────────────────────────────────────────────────────────────────
# Projects / Sections / Labels / Comments
# ───────────────────────────────────────────────────────────────────
def get_projects() -> list[dict]:
    return _get_all("/projects")


def create_project(name: str) -> dict:
    return _request("POST", "/projects", body={"name": name})


def get_sections(project_id: Optional[str] = None) -> list[dict]:
    return _get_all("/sections", params={"project_id": project_id})


def create_section(name: str, project_id: str) -> dict:
    return _request("POST", "/sections", body={"name": name, "project_id": project_id})


def get_labels() -> list[dict]:
    return _get_all("/labels")


def create_label(name: str) -> dict:
    return _request("POST", "/labels", body={"name": name})


def get_comments(task_id: str) -> list[dict]:
    return _get_all("/comments", params={"task_id": task_id})


def add_comment(task_id: str, content: str) -> dict:
    return _request("POST", "/comments", body={"task_id": task_id, "content": content})


# ───────────────────────────────────────────────────────────────────
# CLI smoke test:  python3 -m lib.todoist whoami | projects | tasks
# ───────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "projects"
    try:
        if cmd == "projects":
            ps = get_projects()
            print(f"{len(ps)} projects")
            for p in ps:
                print(f"  {p.get('id')}  {p.get('name')}")
        elif cmd == "tasks":
            ts = get_tasks()
            print(f"{len(ts)} active tasks")
            for t in ts[:20]:
                print(f"  {t.get('id')}  p{t.get('priority')}  {t.get('content')}")
        elif cmd == "labels":
            for l in get_labels():
                print(f"  {l.get('id')}  {l.get('name')}")
        else:
            print(f"unknown: {cmd} (use projects|tasks|labels)", file=sys.stderr)
            sys.exit(2)
    except TodoistError as e:
        print(f"Todoist error: {e}", file=sys.stderr)
        sys.exit(1)
