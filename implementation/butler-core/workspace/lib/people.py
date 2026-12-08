"""People notes — `People/**/<name>.md` in the vault, organised in subfolders
(Family, Friends, Doctors, Teachers, Business, Finance, Projects, Study, Bread,
External). The inbox classifier records a GROUNDED dated entry about a person:
a faithful note of what was actually communicated (never inferred/invented).

Matching existing people is done by the CLASSIFIER (it reads the People/ tree and
fuzzy-matches names, choosing the right existing note or a subfolder for a new
person), then passes the exact target `path` here. This module just appends a dated
block (create-with-frontmatter if new). Append-only by design — policy allows
append+create under People/** (see policies/write.yaml); never overwrites.
"""
from __future__ import annotations

import datetime as dt
import os
import re

from lib import vault

PEOPLE_DIR = "People"


def _safe_name(name: str) -> str:
    n = re.sub(r"[\\/:*?\"<>|]+", " ", name.strip())
    return re.sub(r"\s{2,}", " ", n).strip() or "Unknown"


def list_people() -> list[str]:
    """All existing person-note vault paths (People/**/<name>.md), for the
    classifier to match against. Excludes attachments folders."""
    root = vault.vault_root() / PEOPLE_DIR
    out = []
    for dp, _dn, fns in os.walk(root):
        if "attachments" in dp:
            continue
        for fn in fns:
            if fn.endswith(".md"):
                rel = os.path.relpath(os.path.join(dp, fn), vault.vault_root())
                out.append(rel)
    return sorted(out)


def default_path(name: str, subfolder: str = "") -> str:
    name = _safe_name(name)
    sub = (subfolder or "").strip().strip("/")
    return f"{PEOPLE_DIR}/{sub}/{name}.md" if sub else f"{PEOPLE_DIR}/{name}.md"


def observe(name: str, observation: str, *, path: str = "", subfolder: str = "",
            source: str = "ingest-classifier", when: str = "") -> str:
    """Append a GROUNDED dated observation about `name`.
    `path` = exact vault path the classifier chose (existing note or a new one in a
    subfolder). If empty, falls back to People/<subfolder>/<name>.md. Creates with
    frontmatter on first write, else appends a dated block. Returns the path."""
    name = _safe_name(name)
    observation = observation.strip()
    if not observation:
        raise ValueError("empty observation")
    rel = path.strip() or default_path(name, subfolder)
    if not rel.startswith(PEOPLE_DIR + "/"):
        raise ValueError(f"path must be under {PEOPLE_DIR}/: {rel!r}")
    today = when or dt.date.today().isoformat()
    block = f"\n## {today}\n- {observation}\n"

    try:
        vault.read(rel)
        exists = True
    except FileNotFoundError:
        exists = False

    if exists:
        vault.append(rel, block, source=source)
    else:
        header = (
            "---\n"
            "type: person\n"
            f"name: {name}\n"
            "managed_by: ai-butler\n"
            f"created: {today}\n"
            "---\n\n"
            f"# {name}\n"
            + block
        )
        vault.create(rel, header, source=source, source_metadata=True)
    return rel
