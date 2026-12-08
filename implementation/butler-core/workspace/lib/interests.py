"""Interests manager — append / read entries in Goals/Interests.md.

This is the user-facing "what topics interest me" file in the vault.
The butler reads it for relevance scoring (news, research, opportunity detection).
The user edits it directly in Obsidian; the butler can also append (with allow-by-policy).
"""
from __future__ import annotations

import datetime as dt
import sys

from lib import vault

INTERESTS_PATH = "Goals/Interests.md"

TEMPLATE = """---
type: interests
managed_by: ai-butler+human
last_updated: {today}
---

# Interests

The Butler reads this file for relevance scoring (news intake, research suggestions,
opportunity detection). Edit freely in Obsidian. The Butler may propose additions
based on observed patterns; you approve before they land here.

## Topics

<!-- One bullet per topic. Be specific — "AI agent architectures" beats "AI". -->

## People / accounts to watch

<!-- @handle or "Name (Org)" — one per bullet. -->

## Currently learning

<!-- Things you're actively studying. Time-bounded; review monthly. -->

## Inspirations / aspirations

<!-- Longer-horizon things; not actionable today but shape direction. -->

## Not interested in

<!-- Useful for the butler to know what to filter OUT of news/research. -->
"""

SECTION_ALIASES = {
    "topics": "Topics",
    "people": "People / accounts to watch",
    "learning": "Currently learning",
    "inspirations": "Inspirations / aspirations",
    "not": "Not interested in",
}


def ensure() -> str:
    """Create Goals/Interests.md from template if missing. Returns the vault-relative path."""
    try:
        vault.read(INTERESTS_PATH)
        return INTERESTS_PATH
    except FileNotFoundError:
        body = TEMPLATE.format(today=dt.date.today().isoformat())
        vault.create(INTERESTS_PATH, body, source="interests-bootstrap")
        return INTERESTS_PATH


def add(text: str, section: str = "topics", *, source: str = "chat") -> str:
    """Append a bullet under the named section. Returns the vault-relative path."""
    ensure()
    section_name = SECTION_ALIASES.get(section.lower(), section)
    content = vault.read(INTERESTS_PATH)
    lines = content.splitlines()
    out = []
    inserted = False
    i = 0
    while i < len(lines):
        out.append(lines[i])
        if not inserted and lines[i].strip() == f"## {section_name}":
            # Walk to end of section (next ## or EOF), insert bullet there
            j = i + 1
            while j < len(lines) and not lines[j].startswith("## "):
                out.append(lines[j])
                j += 1
            # Trim trailing blank line(s) we just appended, then insert
            while out and out[-1].strip() == "":
                out.pop()
            out.append(f"- {text}")
            out.append("")  # blank line before next section
            inserted = True
            i = j
            continue
        i += 1
    if not inserted:
        # Section doesn't exist; append it at the end
        out.append("")
        out.append(f"## {section_name}")
        out.append("")
        out.append(f"- {text}")
        out.append("")
    new_content = "\n".join(out)
    if not new_content.endswith("\n"):
        new_content += "\n"
    vault.edit(INTERESTS_PATH, new_content, source=source)
    return INTERESTS_PATH


def read() -> str:
    ensure()
    return vault.read(INTERESTS_PATH)


def _main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__, file=sys.stderr)
        print("\nUsage:", file=sys.stderr)
        print("  python3 -m lib.interests add 'AI agent architectures'", file=sys.stderr)
        print("  python3 -m lib.interests add --section people '@simonw'", file=sys.stderr)
        print("  python3 -m lib.interests read", file=sys.stderr)
        return 2
    cmd = argv[0]
    if cmd == "add":
        section = "topics"
        rest = argv[1:]
        if rest and rest[0] == "--section":
            section = rest[1]
            rest = rest[2:]
        if not rest:
            sys.stderr.write("usage: add [--section topics|people|learning|inspirations|not] 'text'\n")
            return 2
        path = add(" ".join(rest), section=section)
        print(path)
        return 0
    elif cmd == "read":
        sys.stdout.write(read())
        return 0
    elif cmd == "ensure":
        print(ensure())
        return 0
    else:
        sys.stderr.write(f"unknown command: {cmd}\n")
        return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
