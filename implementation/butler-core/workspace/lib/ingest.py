"""Message ingest core — route allowlisted Telegram/WhatsApp sources into the
butler's existing primitives.

Phase 1 (Boris 2026-05-30): allowlisted NEWS channels → cheap pre-filter against
interests → research-worthy posts become `research.capture(...)` entries, which the
daily deep-research drain then investigates on Opus 4.8.

Privacy: ONLY sources explicitly added to the allowlist are processed. Everything
else the userbot sees is ignored and never stored. Project chats (allowlist role
`project:<name>`) are recognised here but their extraction is Phase 2 (stubbed).

The runner (bin/tg-userbot) imports this; classification is cheap keyword matching
(no LLM per message) — the expensive deep research happens only for matched topics.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
from pathlib import Path
from typing import Optional

from lib import research

WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
ALLOWLIST_FILE = WORKSPACE / "state" / "ingest-sources.json"
INGEST_LOG = WORKSPACE / "logs" / "ingest.jsonl"
PROJECT_BUFFER_DIR = WORKSPACE / "state" / "project-buffers"  # raw chat msgs, pre-digest (non-vault)

# Seed keywords for the news pre-filter (merged with Goals/Interests.md topics).
# Cheap substring match — selective enough to avoid capturing every post, broad
# enough to catch Boris's themes. Tune the allowlist / Interests.md to adjust.
SEED_KEYWORDS = [
    "vibe coding", "vibe-coding", "claude code", "codex", "cursor", "copilot",
    "agent", "agentic", "llm", "gpt", "opus", "sonnet", "anthropic", "openai",
    "ai research", "benchmark", "fine-tun", "rag", "mcp", "open-source model",
    "обучение модели", "ИИ", "нейросет", "исследовани",
]
MIN_LEN = 80  # ignore very short posts (stickers/reactions/one-liners)


# ───────────────────────────────────────────────────────────────────
# Allowlist
# ───────────────────────────────────────────────────────────────────
@dataclasses.dataclass
class Source:
    id: str            # telegram chat/channel id (as string) or wa jid
    kind: str          # "news" | "project"
    project: str = ""  # set when kind == "project"
    title: str = ""    # human label
    platform: str = "telegram"
    added_at: str = ""


def _load_raw() -> list[dict]:
    if not ALLOWLIST_FILE.exists():
        return []
    try:
        return json.loads(ALLOWLIST_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return []


def load_sources() -> list[Source]:
    return [Source(**s) for s in _load_raw()]


def _save(sources: list[Source]) -> None:
    ALLOWLIST_FILE.parent.mkdir(parents=True, exist_ok=True)
    ALLOWLIST_FILE.write_text(
        json.dumps([dataclasses.asdict(s) for s in sources], indent=2, ensure_ascii=False)
    )


def get_source(source_id: str) -> Optional[Source]:
    for s in load_sources():
        if s.id == str(source_id):
            return s
    return None


def add_source(source_id: str, role: str, *, title: str = "", platform: str = "telegram") -> Source:
    """role = 'news' or 'project:<name>'. Idempotent on id (updates in place)."""
    source_id = str(source_id)
    if role == "news":
        kind, project = "news", ""
    elif role.startswith("project:"):
        kind, project = "project", role.split(":", 1)[1].strip()
        if not project:
            raise ValueError("project role needs a name: project:<name>")
    else:
        raise ValueError("role must be 'news' or 'project:<name>'")

    sources = load_sources()
    item = Source(id=source_id, kind=kind, project=project, title=title,
                  platform=platform, added_at=dt.datetime.now().isoformat(timespec="seconds"))
    sources = [s for s in sources if s.id != source_id] + [item]
    _save(sources)
    return item


def remove_source(source_id: str) -> bool:
    sources = load_sources()
    kept = [s for s in sources if s.id != str(source_id)]
    if len(kept) == len(sources):
        return False
    _save(kept)
    return True


# Title markers for AUTO-adding newly-found channels as news (daily refresh).
# Title-based (broader than per-message), so a channel ABOUT AI gets picked up
# even if a given post doesn't match. Tuned to Boris's themes; non-AI channels
# (news/politics/lifestyle) are left out.
# Substring markers (low collision in Cyrillic / longer Latin). "ии" must be a
# substring so prefixes like "ИИволюция" match.
CHANNEL_RELEVANCE_MARKERS = [
    "ии", "нейро", "neuro", "llm", "gpt", "machine learning",
    "coding", "разработ", "vibe", "agent", "агент", "research", "ресерч",
    "иссл", "prompt", "промпт",
]
# Boundary markers: short Latin tokens that collide as substrings ("ai" in
# "ukraine", "again", "email"). Require non-letter boundaries on both sides.
CHANNEL_BOUNDARY_MARKERS = ["ai"]


def channel_is_relevant(title: str) -> bool:
    """True if a channel TITLE looks AI/coding/research-related (for daily auto-add)."""
    if not title:
        return False
    low = title.lower()
    if any(m in low for m in CHANNEL_RELEVANCE_MARKERS):
        return True
    for m in CHANNEL_BOUNDARY_MARKERS:
        if re.search(r"(?<![a-z])" + re.escape(m) + r"(?![a-z])", low):
            return True
    return False


def auto_add_channel(source_id: str, title: str) -> bool:
    """Add a broadcast channel as news IF relevant and not already known.
    Returns True if newly added. Used by the userbot's daily refresh."""
    if get_source(str(source_id)) is not None:
        return False  # already mapped (news or project) — never override
    if not channel_is_relevant(title):
        return False
    add_source(str(source_id), "news", title=title)
    return True


# ───────────────────────────────────────────────────────────────────
# Cheap news pre-filter (no LLM)
# ───────────────────────────────────────────────────────────────────
def _interest_keywords() -> list[str]:
    """SEED_KEYWORDS + bullet topics from the vault's Goals/Interests.md (if present)."""
    kws = list(SEED_KEYWORDS)
    try:
        from lib import vault
        txt = vault.read("Goals/Interests.md")
        in_topics = False
        for line in txt.splitlines():
            if line.strip().lower().startswith("## topics"):
                in_topics = True
                continue
            if in_topics and line.startswith("## "):
                break
            if in_topics:
                m = re.match(r"\s*[-*]\s+(.+)", line)
                if m:
                    kws.append(m.group(1).strip().lower())
    except Exception:
        pass
    return [k for k in (k.strip().lower() for k in kws) if len(k) >= 3]


def is_research_worthy(text: str) -> tuple[bool, list[str]]:
    """Cheap: post is long enough AND mentions an interest keyword. Returns
    (worthy, matched_terms)."""
    if not text or len(text.strip()) < MIN_LEN:
        return False, []
    low = text.lower()
    matched = [k for k in _interest_keywords() if k in low]
    return (len(matched) > 0), matched[:6]


def extract_topic(text: str, max_len: int = 110) -> str:
    """A concise topic title from a post: first meaningful line, stripped of
    markdown/urls/emoji-ish noise, truncated."""
    for raw in text.splitlines():
        line = raw.strip()
        line = re.sub(r"https?://\S+", "", line)              # drop urls
        line = re.sub(r"[*_`#>]+", "", line)                  # drop md markers
        line = re.sub(r"\s{2,}", " ", line).strip(" -•—·")
        if len(line) >= 12:
            return line[:max_len].strip()
    flat = " ".join(text.split())
    return flat[:max_len].strip() or "untitled"


# ───────────────────────────────────────────────────────────────────
# Routing
# ───────────────────────────────────────────────────────────────────
def _log(event: dict) -> None:
    try:
        INGEST_LOG.parent.mkdir(parents=True, exist_ok=True)
        event["at"] = dt.datetime.now().isoformat(timespec="seconds")
        with INGEST_LOG.open("a") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        pass


def handle_message(source_id: str, text: str, *, title: str = "", link: str = "") -> dict:
    """Entry point the userbot calls per incoming message. Routes by allowlist role.
    Returns a small dict describing the action (for logging/tests). Never raises on
    routing — only allowlisted sources do anything."""
    src = get_source(source_id)
    if src is None:
        return {"action": "ignore", "reason": "not in allowlist", "source_id": str(source_id)}

    if src.kind == "news":
        worthy, matched = is_research_worthy(text)
        if not worthy:
            return {"action": "skip", "reason": "no interest match", "source_id": src.id}
        topic = extract_topic(text)
        note_bits = [f"From Telegram channel {src.title or src.id}"]
        if link:
            note_bits.append(link)
        excerpt = " ".join(text.split())[:300]
        note_bits.append(f"Excerpt: {excerpt}")
        t = research.capture(topic, source="news", note=" · ".join(note_bits))
        out = {"action": "captured", "slug": t.slug, "topic": topic,
               "matched": matched, "source_id": src.id}
        _log(out)
        return out

    if src.kind == "project":
        # Buffer the raw message (workspace, non-vault). A daily digest job has the
        # butler summarize project-relevant info into Projects/<name>/Chat Digests/.
        if text and text.strip():
            _buffer_project_message(src, text, link=link)
        return {"action": "buffered", "project": src.project, "source_id": src.id}

    return {"action": "ignore", "reason": f"unknown kind {src.kind}", "source_id": src.id}


# ───────────────────────────────────────────────────────────────────
# Project chat buffering + daily digest (Phase 2)
# ───────────────────────────────────────────────────────────────────
def _safe_id(chat_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(chat_id))


def _project_buffer_file(chat_id: str) -> Path:
    return PROJECT_BUFFER_DIR / f"{_safe_id(chat_id)}.jsonl"


def _buffer_project_message(src: Source, text: str, *, link: str = "") -> None:
    try:
        PROJECT_BUFFER_DIR.mkdir(parents=True, exist_ok=True)
        rec = {"at": dt.datetime.now().isoformat(timespec="seconds"),
               "project": src.project, "chat_id": src.id,
               "text": " ".join(text.split()), "link": link}
        with _project_buffer_file(src.id).open("a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def pending_project_buffers() -> list[dict]:
    """Project chats that have buffered (un-digested) messages."""
    out = []
    for s in load_sources():
        if s.kind != "project":
            continue
        bf = _project_buffer_file(s.id)
        if bf.exists():
            n = sum(1 for _ in bf.open())
            if n:
                out.append({"chat_id": s.id, "project": s.project, "title": s.title, "count": n})
    return out


def read_project_buffer(chat_id: str) -> list[dict]:
    bf = _project_buffer_file(chat_id)
    if not bf.exists():
        return []
    msgs = []
    for line in bf.read_text().splitlines():
        try:
            msgs.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return msgs


def clear_project_buffer(chat_id: str) -> int:
    bf = _project_buffer_file(chat_id)
    if not bf.exists():
        return 0
    n = sum(1 for _ in bf.open())
    bf.unlink()
    return n


def save_project_digest(project: str, digest_md: str, *, chat_title: str = "") -> str:
    """File a butler-produced chat digest into the vault (auto-allowed by policy
    for Projects/<name>/Chat Digests/ with source metadata). Returns the rel path."""
    from lib import vault
    body = digest_md.strip()
    if not body.startswith("---"):
        fm = (
            "---\n"
            "type: chat-digest\n"
            f"project: {json.dumps(project, ensure_ascii=False)}\n"
            f"source_chat: {json.dumps(chat_title or project, ensure_ascii=False)}\n"
            "source: telegram-chat\n"
            f"generated_at: {dt.datetime.now().isoformat(timespec='seconds')}\n"
            "managed_by: ai-butler\n"
            "---\n\n"
        )
        body = fm + body
    rel = f"Projects/{project}/Chat Digests/{dt.date.today().isoformat()}.md"
    vault.create(rel, body, source="telegram-chat", source_metadata=True)
    return rel
