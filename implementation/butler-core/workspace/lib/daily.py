"""Daily Note Manager — append events, status, decisions to today's note."""
from __future__ import annotations

import datetime as dt
import sys
from typing import Optional

from lib import vault

DAILY_HEADER_TEMPLATE = """---
type: daily-note
date: {date}
managed_by: ai-butler
---

# {date_human}

## Events

## Tasks captured

## Decisions

## Status notes
"""


def ensure_today(date: Optional[dt.date] = None) -> str:
    """Create today's daily note if missing. Returns vault-relative path."""
    d = date or dt.date.today()
    rel = vault.daily_note_path(d)
    target = vault._resolve_in_vault(rel)
    if target.exists():
        return rel
    content = DAILY_HEADER_TEMPLATE.format(
        date=d.isoformat(),
        date_human=d.strftime("%A, %B %d, %Y"),
    )
    vault.create(rel, content, source="daily-bootstrap")
    return rel


def append_event(text: str, *, section: str = "Events",
                 date: Optional[dt.date] = None, source: str = "chat") -> str:
    """Append a bullet to the named section of today's daily note."""
    rel = ensure_today(date)
    content = vault.read(rel)
    needle = f"## {section}"
    if needle not in content:
        # Append section if missing
        vault.append(rel, f"\n{needle}\n- {text}\n", source=source)
        return rel
    # Insert under the section header
    lines = content.splitlines()
    new_lines = []
    inserted = False
    for i, line in enumerate(lines):
        new_lines.append(line)
        if not inserted and line.strip() == needle:
            # Find next header or EOF; insert just before
            j = i + 1
            while j < len(lines) and not lines[j].startswith("## "):
                j += 1
            # Re-render: insert at end of section
            section_end = j
            # Rewind: instead of mid-stream, mark insert position
            # We'll handle by simpler edit below
            inserted = True
    # Use a re-build approach
    out = []
    i = 0
    while i < len(lines):
        out.append(lines[i])
        if lines[i].strip() == needle:
            # Skip to end of section, then insert
            j = i + 1
            while j < len(lines) and not lines[j].startswith("## "):
                out.append(lines[j])
                j += 1
            # Insert bullet before next section
            out.append(f"- {text}")
            i = j
            continue
        i += 1
    new_content = "\n".join(out) + "\n"
    vault.edit(rel, new_content, source=source)
    return rel


def append_decision(text: str, **kw) -> str:
    return append_event(text, section="Decisions", **kw)


def append_status(text: str, **kw) -> str:
    return append_event(text, section="Status notes", **kw)


def read_today(date: Optional[dt.date] = None) -> str:
    rel = vault.daily_note_path(date or dt.date.today())
    try:
        return vault.read(rel)
    except FileNotFoundError:
        return ""


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    cmd = sys.argv[1]
    if cmd == "ensure":
        print(ensure_today())
    elif cmd == "append":
        section = "Events"
        args = sys.argv[2:]
        # Accept both --section=X and --section X
        i = 0
        rest = []
        while i < len(args):
            a = args[i]
            if a.startswith("--section="):
                section = a.split("=", 1)[1]
            elif a == "--section" and i + 1 < len(args):
                section = args[i + 1]
                i += 1
            else:
                rest.append(a)
            i += 1
        text = " ".join(rest)
        print(append_event(text, section=section))
    elif cmd == "read":
        print(read_today(), end="")
    else:
        sys.stderr.write(f"unknown command: {cmd}\n")
        sys.exit(2)
