"""Research queue — capture topics, drain them via deep research, file reports.

Two-stage pipeline (Boris 2026-05-30):
  1. CAPTURE — an "important moment" (news / project / Boris) becomes a queued
     topic: a human-visible stub in the vault `Research/To Research/` AND an entry
     in the workspace queue state.
  2. DRAIN — a daily cron tells the butler to research every queued topic with
     Claude Code (deep, no API keys). Each finished report lands in the vault
     `Research/AI Generated Research/<category>/`, the queue entry flips to done, its
     To-Research stub is deleted, and the dispatch-completion wake brings the butler
     back to summarize it in Telegram.

Vault policy (policies/write.yaml) allows `create` under `Research/**` with source
metadata, plus two narrow butler-only exceptions added 2026-08-03: `move` (filing a
report into its category folder, archiving a superseded one) and `delete` of the
butler's own `To Research/` stubs. Report CONTENT is still write-once — only the
location of butler's own artifacts changes. Mutable queue state lives here in the
workspace (state/research-queue.json), outside the vault and freely writable.

CLI: see bin/butler-research.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
import unicodedata
from pathlib import Path
from typing import Optional

from lib import vault

WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
STATE_FILE = WORKSPACE / "state" / "research-queue.json"

CATEGORIES_FILE = WORKSPACE / "state" / "research-categories.json"

TO_RESEARCH_DIR = "Research/To Research"            # vault-relative, stubs
REPORT_DIR      = "Research/AI Generated Research"   # vault-relative, finished reports
ARCHIVE_DIR     = "Research/Archive"                 # vault-relative, superseded reports

# ── Dedup thresholds (calibrated 2026-08-03 on the real 279-report corpus) ──────
# Two signals, because they fail differently:
#   topic↔topic — new topic string vs the stored topic string of a past one.
#     Symmetric and precise: at 0.88 only 4 false hits in 74k pairs. Blind to the
#     "short Telegram post vs well-formed research question" case ("Ах да, еще
#     Sonnet 5 вышел." scores 0.58 against the real Sonnet 5 report).
#   topic→document — new topic string vs the averaged vector of a finished report.
#     Ranks the right report #1 for 97% of topics, but the absolute scale is
#     compressed (a topic never exceeds ~0.87 even against its OWN report), so it
#     can only be trusted as a strong signal near the top of its range.
# Hence three zones instead of a single cutoff. Numbers below the gray floor mean
# "certainly unrelated"; above the certain line, "certainly the same". In between no
# threshold is honest — a rephrasing like "Экспортный контроль США на frontier-модели"
# ranks its eight older reports #1..#8 yet scores only 0.69 — so the decision goes to
# the research worker, which skims the candidates and judges with the text in hand.
# Measured on the corpus: thresholds alone catch 58% of real duplicates; thresholds +
# worker judgement reach 94%, and the worker is handed a median of 2 candidates
# (p90 = 5, capped at k). 23% of topics are decided outright with no extra reading.
SIM_CERTAIN_TOPIC = 0.88   # 4 false hits in 74k pairs — safe to act on unattended
SIM_CERTAIN_DOC   = 0.85
SIM_MERGE_TOPIC   = 0.80   # ≥2 mutually-similar neighbours here → consolidate
SIM_GRAY_TOPIC    = 0.60   # below BOTH gray floors → certainly a new topic
SIM_GRAY_DOC      = 0.68
MERGE_MAX         = 3      # Boris: "объединять два-три research'а в один"
CATEGORY_SIM      = 0.85   # reuse an existing category instead of coining a synonym

MODES = ("new", "refresh", "merge", "check")

# Curator (①) enqueues from any of these context categories; executor (②) drains.
VALID_SOURCES = (
    "news", "project", "boris",
    "daily", "tasks", "interests", "goals", "reflection", "to-research", "curator",
)


# ───────────────────────────────────────────────────────────────────
# Model
# ───────────────────────────────────────────────────────────────────
@dataclasses.dataclass
class Topic:
    id: str
    slug: str
    topic: str
    source: str
    note: str
    status: str          # queued | done
    captured_at: str
    report_path: str = ""
    completed_at: str = ""
    # Curator-supplied fields (Boris 2026-05-30 — two-scheduler model):
    rationale: str = ""                 # why this needs researching (curator's reasoning)
    context_refs: list = dataclasses.field(default_factory=list)  # vault paths the executor must read
    priority: int = 3                   # 1 (highest) … 5 (lowest); executor drains by priority
    # Categorization + dedup (Boris 2026-08-03). Defaults keep old queue entries loadable.
    category: str = ""                  # folder slug under REPORT_DIR; "" → resolved at capture
    mode: str = "new"                   # new | refresh | merge | check — see MODES
    supersedes: list = dataclasses.field(default_factory=list)   # report paths this run replaces
    candidates: list = dataclasses.field(default_factory=list)   # gray-band neighbours for the worker to judge


@dataclasses.dataclass
class Neighbour:
    """An existing report (or queued topic) that looks like the topic being captured."""
    path: str            # vault-relative report path; "" for a still-queued topic
    slug: str
    topic: str
    topic_sim: float     # topic string ↔ topic string
    doc_sim: float       # topic string → report document vector (0.0 if not researched yet)
    status: str          # done | queued

    @property
    def score(self) -> float:
        return max(self.topic_sim, self.doc_sim)

    def is_certain(self) -> bool:
        return self.topic_sim >= SIM_CERTAIN_TOPIC or self.doc_sim >= SIM_CERTAIN_DOC

    def is_gray(self) -> bool:
        return self.topic_sim >= SIM_GRAY_TOPIC or self.doc_sim >= SIM_GRAY_DOC


def _now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _today() -> str:
    return dt.date.today().isoformat()


# Cyrillic → Latin so Russian topics produce a STABLE, meaningful slug. (Without
# this, NFKD+ascii-ignore dropped all Cyrillic and the slug was built from whatever
# stray Latin survived — e.g. "…(по ссылке из To Research)" → slug "to-research",
# which both looked like garbage and broke dedup. Boris 2026-05-30.)
_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya", "є": "ie", "і": "i", "ї": "i", "ґ": "g",
}


def slugify(topic: str, max_len: int = 60) -> str:
    """Kebab slug, ASCII-folded, stable enough to dedup and to match stub↔report.
    Cyrillic is transliterated to Latin first (stable across rephrasings)."""
    s = "".join(_TRANSLIT.get(ch, ch) for ch in topic.lower())
    norm = unicodedata.normalize("NFKD", s)
    ascii_only = norm.encode("ascii", "ignore").decode("ascii")
    base = ascii_only if ascii_only.strip() else s
    base = re.sub(r"[^a-z0-9]+", "-", base)
    base = re.sub(r"-{2,}", "-", base).strip("-")
    return base[:max_len].strip("-") or "topic"


# ───────────────────────────────────────────────────────────────────
# State (workspace, outside vault)
# ───────────────────────────────────────────────────────────────────
def _load() -> list[Topic]:
    if not STATE_FILE.exists():
        return []
    try:
        raw = json.loads(STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    return [Topic(**t) for t in raw]


def _save(items: list[Topic]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps([dataclasses.asdict(t) for t in items], indent=2, ensure_ascii=False))


def get(slug: str) -> Optional[Topic]:
    for t in _load():
        if t.slug == slug:
            return t
    return None


def list_queued(limit: Optional[int] = None, *, by_priority: bool = True) -> list[Topic]:
    """Queued topics. By default ordered by priority (1 highest) then capture time,
    so the executor draining ≤limit picks the most important first."""
    q = [t for t in _load() if t.status == "queued"]
    if by_priority:
        q.sort(key=lambda t: (getattr(t, "priority", 3), t.captured_at))
    if limit is not None and limit >= 0:
        q = q[:limit]
    return q


def covered_to_research() -> list[str]:
    """`Research/To Research/` doc paths already covered by a queued OR done topic.
    The curator reads this to skip folder docs it has already handled — second line
    of defence (after capture's source-dedup) against researching the same doc twice."""
    out: set[str] = set()
    for t in _load():
        for r in (t.context_refs or []):
            if r.startswith(TO_RESEARCH_DIR + "/"):
                out.add(r)
    return sorted(out)


# ───────────────────────────────────────────────────────────────────
# Semantic dedup
# ───────────────────────────────────────────────────────────────────
def _topic_vectors(texts: list[str]):
    """Embed topic strings the SAME way report chunks were embedded, so the numbers
    live on one scale. Returns None when ollama is unavailable — every caller must
    then degrade to slug-only dedup rather than fail."""
    if not texts:
        return None
    try:
        from lib import embeddings as E
        if not E.is_available():
            return None
        return E.embed_docs([E.DOC_TEMPLATE.format(title=t, text=t) for t in texts])
    except Exception:
        return None      # ollama down / numpy missing / index absent — never fatal


def similar(text: str, *, k: int = 5, exclude_slug: str = "") -> list[Neighbour]:
    """Existing reports AND still-queued topics that look like `text`, best first.

    Queued topics are included deliberately: two topics captured on the same day are
    invisible to each other otherwise, and a whole drain cycle can research both.
    Returns [] if embeddings are unavailable — the caller falls back to slug dedup.
    """
    items = [t for t in _load() if t.slug != exclude_slug]
    if not items:
        return []

    vecs = _topic_vectors([text] + [t.topic for t in items])
    if vecs is None:
        return []
    query, topic_mat = vecs[0], vecs[1:]
    topic_sims = (topic_mat @ query).tolist()

    doc_sims = {}
    try:
        from lib import embeddings as E
        paths, mat = E.doc_vectors(REPORT_DIR + "/")
        if len(paths):
            sims = (mat @ query).tolist()
            doc_sims = dict(zip(paths, sims))
    except Exception:
        doc_sims = {}

    out = [
        Neighbour(path=t.report_path, slug=t.slug, topic=t.topic,
                  topic_sim=round(float(topic_sims[i]), 4),
                  doc_sim=round(float(doc_sims.get(t.report_path, 0.0)), 4),
                  status=t.status)
        for i, t in enumerate(items)
    ]
    out = [nb for nb in out if nb.is_gray()]
    out.sort(key=lambda nb: nb.score, reverse=True)
    return out[:k]


def _mutually_similar(neighbours: list[Neighbour]) -> list[Neighbour]:
    """Largest group (≤MERGE_MAX) whose members are ALL pairwise similar, seeded by
    the best neighbour. Complete linkage on purpose: single-linkage chaining at this
    threshold once glued 40 unrelated reports into one blob through intermediates."""
    pool, seen = [], set()
    for nb in neighbours:                      # callers may concatenate overlapping lists
        if nb.path and nb.path not in seen and nb.topic_sim >= SIM_MERGE_TOPIC:
            seen.add(nb.path)
            pool.append(nb)
    if len(pool) < 2:
        return []
    vecs = _topic_vectors([nb.topic for nb in pool])
    if vecs is None:
        return []
    sims = vecs @ vecs.T
    group = [0]
    for i in range(1, len(pool)):
        if len(group) >= MERGE_MAX:
            break
        if all(float(sims[i][j]) >= SIM_MERGE_TOPIC for j in group):
            group.append(i)
    return [pool[i] for i in group] if len(group) >= 2 else []


def classify(text: str, *, exclude_slug: str = "") -> tuple[str, list[str], list[dict]]:
    """Decide how a topic should be researched: (mode, supersedes, candidates).

    refresh — one certain duplicate: re-research it and replace the old report.
    merge   — 2-3 mutually similar reports: consolidate them into one.
    check   — gray band: the worker reads the candidates and decides for itself.
    new     — nothing close.
    """
    neighbours = similar(text, exclude_slug=exclude_slug)
    if not neighbours:
        return "new", [], []

    def rest(chosen: list[str]) -> list[dict]:
        # Neighbours we did NOT auto-select are still worth showing: the third Kimi K3
        # report sits at 0.69 and belongs in the same consolidation even though no
        # threshold picked it. The worker decides whether to fold them in.
        return [dataclasses.asdict(nb) for nb in neighbours if nb.path not in chosen]

    certain = [nb for nb in neighbours if nb.is_certain() and nb.path]
    if certain:
        group = _mutually_similar(certain + neighbours)
        if len(group) >= 2:
            paths = [nb.path for nb in group]
            return "merge", paths, rest(paths)
        return "refresh", [certain[0].path], rest([certain[0].path])

    group = _mutually_similar(neighbours)
    if len(group) >= 2:
        paths = [nb.path for nb in group]
        return "merge", paths, rest(paths)

    return "check", [], rest([])


# ───────────────────────────────────────────────────────────────────
# Category registry — the curator names categories freely (Boris 2026-08-03),
# the registry keeps that freedom from turning into 40 synonyms of "AI coding".
# ───────────────────────────────────────────────────────────────────
def _load_categories() -> list[dict]:
    if not CATEGORIES_FILE.exists():
        return []
    try:
        return json.loads(CATEGORIES_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return []


def _save_categories(items: list[dict]) -> None:
    CATEGORIES_FILE.parent.mkdir(parents=True, exist_ok=True)
    CATEGORIES_FILE.write_text(json.dumps(items, indent=2, ensure_ascii=False))


def list_categories() -> list[dict]:
    return sorted(_load_categories(), key=lambda c: -c.get("count", 0))


def resolve_category(name: str, *, description: str = "", bump: bool = True) -> str:
    """Map a free-form category name onto the registry, returning its folder slug.

    Exact slug hit → reuse. Otherwise the closest existing category by embedding:
    ≥CATEGORY_SIM reuses it ("AI-кодинг" and "AI coding tools" become one folder),
    below that a new category is registered. With ollama down only the exact match
    works, which at worst creates a near-duplicate folder the monthly sweep reports.
    """
    name = (name or "").strip()
    if not name:
        return "misc"
    slug = slugify(name, max_len=40)
    items = _load_categories()

    for c in items:
        if c["slug"] == slug:
            if bump:
                c["count"] = c.get("count", 0) + 1
                _save_categories(items)
            return c["slug"]

    if items:
        vecs = _topic_vectors([f"{name}. {description}".strip()] +
                              [f"{c['title']}. {c.get('description','')}".strip() for c in items])
        if vecs is not None:
            sims = (vecs[1:] @ vecs[0]).tolist()
            best = max(range(len(items)), key=lambda i: sims[i])
            if float(sims[best]) >= CATEGORY_SIM:
                if bump:
                    items[best]["count"] = items[best].get("count", 0) + 1
                    items[best].setdefault("aliases", [])
                    if name not in items[best]["aliases"]:
                        items[best]["aliases"].append(name)
                    _save_categories(items)
                return items[best]["slug"]

    items.append({"slug": slug, "title": name, "description": description,
                  "created_at": _now_iso(), "count": 1 if bump else 0, "aliases": []})
    _save_categories(items)
    return slug


# ───────────────────────────────────────────────────────────────────
# Capture
# ───────────────────────────────────────────────────────────────────
def capture(topic: str, *, source: str = "boris", note: str = "",
            rationale: str = "", context_refs: Optional[list] = None,
            priority: int = 3, category: str = "",
            mode: str = "", supersedes: Optional[list] = None) -> Topic:
    """Queue a topic. Dedup: an already-queued same-slug topic is returned as-is
    (no duplicate stub). Writes the human stub to the vault and the queue entry.

    Curator (①) extras: `rationale` (why research this), `context_refs` (vault
    paths the executor must read — e.g. the originating To-Research doc), and
    `priority` (1 highest … 5 lowest) which orders the executor's ≤10 drain."""
    topic = topic.strip()
    if not topic:
        raise ValueError("topic is empty")
    if source not in VALID_SOURCES:
        raise ValueError(f"source must be one of {VALID_SOURCES}, got {source!r}")
    context_refs = [r.strip() for r in (context_refs or []) if r and r.strip()]
    try:
        priority = max(1, min(5, int(priority)))
    except (TypeError, ValueError):
        priority = 3

    if mode and mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")

    slug = slugify(topic)
    items = _load()
    # Dedup 1 — same slug already queued OR already researched (done): no-op.
    # (Stable transliterated slug means the same topic rephrased ≈ same slug.)
    # EXCEPTION: an explicit `refresh`/`merge` re-researches a topic ON PURPOSE, and
    # the slug matching an existing report is the normal case there, not a duplicate.
    # Re-queue the existing entry in place rather than returning it untouched — one
    # entry per slug is an invariant the rest of the module relies on.
    for t in items:
        if t.slug != slug:
            continue
        if mode in ("", "new"):
            return t
        t.status = "queued"
        t.mode = mode
        t.supersedes = [p for p in (supersedes or []) if p]
        t.candidates = []
        t.priority = priority
        t.captured_at = _now_iso()
        t.completed_at = ""
        t.report_path = ""      # the previous report is in `supersedes` now
        if rationale.strip():
            t.rationale = rationale.strip()
        if category:
            t.category = resolve_category(category, description=rationale)
        if context_refs:
            t.context_refs = context_refs
        _save(items)
        _write_stub(t)
        return t
    # Dedup 2 — the originating To-Research source doc is already covered by a
    # queued/done topic: no-op. Makes the SOURCE doc (not the LLM's phrasing) the
    # dedup key, so a folder doc is NEVER researched twice even if the curator
    # rephrases the topic next day. Shared context (Goals/Interests.md, Daily Notes)
    # is NOT a dedup key — only docs under Research/To Research/.
    new_seed = {r for r in context_refs if r.startswith(TO_RESEARCH_DIR + "/")}
    if new_seed:
        for t in items:
            covered = {r for r in (t.context_refs or []) if r.startswith(TO_RESEARCH_DIR + "/")}
            if new_seed & covered:
                return t

    # Dedup 3 — SEMANTIC (Boris 2026-08-03). Slug dedup only ever caught the exact
    # same wording; this is what stops "Вышла Kimi K3" being researched a fourth
    # time under a fresh slug. The topic is still queued — what changes is HOW it
    # gets researched (refresh an old report / merge several / just check first).
    # An explicit mode skips the check — the caller already knows the answer (the
    # one-off consolidation of the 33 duplicate groups computed its own grouping).
    if mode:
        supersedes, candidates = [p for p in (supersedes or []) if p], []
    else:
        mode, supersedes, candidates = classify(topic)

    item = Topic(
        id=dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + slug[:20],
        slug=slug, topic=topic, source=source, note=note,
        status="queued", captured_at=_now_iso(),
        rationale=rationale.strip(), context_refs=context_refs, priority=priority,
        category=resolve_category(category, description=rationale) if category else "",
        mode=mode, supersedes=supersedes, candidates=candidates,
    )

    items.append(item)
    _save(items)
    _write_stub(item)
    return item


def _write_stub(item: Topic) -> None:
    """The human-visible queue entry in the vault (create-only, source metadata
    required by policy). Deleted again by clean_done_stub once researched."""
    refs_yaml = "".join(f"  - {json.dumps(r, ensure_ascii=False)}\n" for r in item.context_refs)
    stub = (
        "---\n"
        "type: research-queue\n"
        f"topic: {json.dumps(item.topic, ensure_ascii=False)}\n"
        f"slug: {item.slug}\n"
        f"source: {item.source}\n"
        f"priority: {item.priority}\n"
        f"category: {item.category or 'unassigned'}\n"
        f"mode: {item.mode}\n"
        "status: queued\n"
        f"captured_at: {item.captured_at}\n"
        + ("supersedes:\n" + "".join(f"  - {json.dumps(p, ensure_ascii=False)}\n" for p in item.supersedes)
           if item.supersedes else "")
        + (f"context_refs:\n{refs_yaml}" if item.context_refs else "")
        + "managed_by: ai-butler\n"
        "---\n\n"
        f"# To research: {item.topic}\n\n"
        f"> Captured {item.captured_at[:10]} from **{item.source}** (priority {item.priority}, mode {item.mode}). "
        f"Queued for deep research (Claude Code).\n"
    )
    if item.rationale:
        stub += f"\n**Why:** {item.rationale}\n"
    if item.supersedes:
        stub += "\n**Заменит собой:**\n" + "".join(f"- `{p}`\n" for p in item.supersedes)
    if item.context_refs:
        stub += "\n**Context to use:**\n" + "".join(f"- `{r}`\n" for r in item.context_refs)
    if item.note:
        stub += f"\n{item.note.strip()}\n"
    rel = f"{TO_RESEARCH_DIR}/{item.captured_at[:10]}-{item.slug}.md"
    try:
        vault.create(rel, stub, source=f"research-capture:{item.source}", source_metadata=True)
    except Exception:
        pass    # a re-queued topic may already have today's stub; the entry is what matters


# ───────────────────────────────────────────────────────────────────
# Report filing + completion
# ───────────────────────────────────────────────────────────────────
def archive_report(rel_path: str, *, reason: str = "superseded") -> bool:
    """Move a finished report into Research/Archive/<year>/. Best-effort: a failure
    must never lose the NEW report that triggered it, so we log and carry on."""
    if not rel_path or not rel_path.startswith(REPORT_DIR + "/"):
        return False
    name = rel_path.rsplit("/", 1)[-1]
    year = (name[:4] if name[:4].isdigit() else _today()[:4])
    dest = f"{ARCHIVE_DIR}/{year}/{name}"
    try:
        return bool(vault.move(rel_path, dest, source="research-archive", reason=reason).ok)
    except Exception:
        return False


def save_report(slug: str, body_md: str, *, topic: str = "", category: str = "",
                supersede: Optional[list] = None) -> str:
    """File a finished deep-research report under the vault and flip the queue
    entry to done. Returns the vault-relative report path.

    Reports land in `<REPORT_DIR>/<category>/<date>-<slug>.md` — a flat folder was
    unreadable by 279 files. Anything the run supersedes (a refreshed original, the
    2-3 sources of a merge) moves to Research/Archive/<year>/ so recall stops
    surfacing retired material while Obsidian keeps it browsable.
    """
    items = _load()
    item = next((t for t in items if t.slug == slug), None)
    topic = topic or (item.topic if item else slug)
    # capture() already resolved the queued topic's category; only a name passed in
    # here (worker override, or a report filed without a queue entry) needs mapping.
    if category:
        category = resolve_category(category, bump=False)
    else:
        category = (item.category if item else "") or "misc"
    rel = f"{REPORT_DIR}/{category}/{_today()}-{slug}.md"

    # The worker adds to this in `check` mode, where the thresholds deliberately
    # made no call and it judged the candidates itself. Self-supersede is filtered:
    # a worker that lists its own output would otherwise archive the report it just
    # wrote and leave nothing behind.
    supersedes = list(item.supersedes) if item else []
    for p in (supersede or []):
        p = (p or "").strip()
        if p and p != rel and p not in supersedes:
            supersedes.append(p)

    body = body_md.strip()
    # Wrap with frontmatter only if the worker didn't already provide it.
    if not body.startswith("---"):
        fm = (
            "---\n"
            "type: research-report\n"
            f"topic: {json.dumps(topic, ensure_ascii=False)}\n"
            f"slug: {slug}\n"
            f"category: {category}\n"
            f"mode: {item.mode if item else 'new'}\n"
            "source: deep-research\n"
            "generated_by: claude-code\n"
            f"generated_at: {_now_iso()}\n"
            + ("supersedes:\n" + "".join(f"  - {json.dumps(p, ensure_ascii=False)}\n" for p in supersedes)
               if supersedes else "")
            + "managed_by: ai-butler\n"
            "---\n\n"
        )
        body = fm + body

    vault.create(rel, body, source="deep-research", source_metadata=True)

    # Retire what this run replaces, THEN index the new file. Order matters: the
    # archive move drops the old paths out of the index, so the fresh report is the
    # only thing a later dedup can match against.
    for old in supersedes:
        archive_report(old, reason=f"superseded by {rel}")

    # Index NOW, not at 03:30. Until this existed a report saved during the 14:00
    # drain was invisible to every check until the next night — which is how five
    # topics got researched twice on 2026-06-19.
    try:
        from lib import embeddings as E
        E.index_file(rel)
    except Exception:
        pass

    if item is None:
        item = Topic(
            id=dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + slug[:20],
            slug=slug, topic=topic, source="boris", note="",
            status="queued", captured_at=_now_iso(),
        )
        items.append(item)
    item.status = "done"
    item.report_path = rel
    item.completed_at = _now_iso()
    _save(items)
    return rel


def mark_done(slug: str, report_path: str = "") -> Optional[Topic]:
    items = _load()
    item = next((t for t in items if t.slug == slug), None)
    if item is None:
        return None
    item.status = "done"
    if report_path:
        item.report_path = report_path
    item.completed_at = _now_iso()
    _save(items)
    return item


def _stub_path(item: Topic) -> str:
    """capture() names the stub `<captured-date>-<slug>.md`."""
    return f"{TO_RESEARCH_DIR}/{(item.captured_at or '')[:10]}-{item.slug}.md"


def clean_done_stub(slug: str) -> bool:
    """Delete a finished topic's To-Research stub.

    `Research/To Research/` is a WORK QUEUE, not a log: Boris wants it to hold only
    what is still pending ("To Research должен быть пуст! Мне не нужен архив",
    2026-08-03). By August it held 296 stubs of which 294 were already researched,
    so the curator re-read 298 files every morning to find two actionable ones.

    Only butler's own stubs are touched — vault.delete refuses anything that is not
    `managed_by: ai-butler` + `type: research-queue`, so Boris's own documents in the
    same folder survive. The report itself is untouched; the deleted stub is
    recoverable from logs/obsidian-snapshots/.
    """
    item = get(slug)
    if item is None or item.status != "done":
        return False
    try:
        return bool(vault.delete(_stub_path(item)).ok)
    except Exception:
        return False


def sweep(*, older_than_days: int = 120, limit: int = 0, dry_run: bool = True) -> dict:
    """Propose (or perform) archiving of reports nobody has superseded but which
    have simply aged out. Dry-run by default — Boris asked to START archiving old
    research, not to have it silently disappear, so the caller shows the list first.
    """
    cutoff = (dt.date.today() - dt.timedelta(days=max(1, int(older_than_days)))).isoformat()
    stale = [t for t in _load()
             if t.status == "done" and t.report_path
             and t.report_path.startswith(REPORT_DIR + "/")
             and (t.completed_at or t.captured_at or "")[:10] < cutoff]
    stale.sort(key=lambda t: (t.completed_at or t.captured_at or ""))
    if limit:
        stale = stale[:limit]
    archived = []
    if not dry_run:
        for t in stale:
            if archive_report(t.report_path, reason=f"aged out (>{older_than_days}d)"):
                archived.append(t.report_path)
    return {"cutoff": cutoff, "candidates": [
                {"slug": t.slug, "topic": t.topic, "path": t.report_path,
                 "completed_at": t.completed_at} for t in stale],
            "archived": archived, "dry_run": dry_run}


def remove(slug: str) -> dict:
    """Dequeue a topic AND delete its To-Research stub (butler-managed only, via the
    gated vault.delete). Use to undo a mistaken/unwanted capture so the curator does
    not re-read a stray stub. Idempotent. Returns what actually happened."""
    items = _load()
    item = next((t for t in items if t.slug == slug), None)
    removed_queue = False
    stub_path = ""
    if item is not None:
        stub_path = _stub_path(item)
        _save([t for t in items if t.slug != slug])
        removed_queue = True
    deleted_stub = False
    if stub_path:
        try:
            deleted_stub = bool(vault.delete(stub_path).ok)
        except Exception:
            deleted_stub = False  # best-effort; never crash the caller
    return {"slug": slug, "removed_queue": removed_queue,
            "deleted_stub": deleted_stub, "stub_path": stub_path}
