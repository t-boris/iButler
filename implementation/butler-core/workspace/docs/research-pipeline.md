# Research pipeline: curator, executor, queue

Moved from AGENTS.md on 2026-10-25 (bootstrap cap); the text is unchanged except the report-correction exception added 2026-10-26.

## Research pipeline — TWO separate schedulers + one shared queue (Boris 2026-05-30)

The queue `Q = state/research-queue.json` is the handoff. Reports live in the vault under `Research/AI Generated Research/`. **Two independent crons, never merged:**
- **① Curator** (`research-curate-daily`, 11:00 CT) — the *smart* one. Decides WHAT to research by reading the whole context, and FILLS Q. Engine = the `curate` route (the model is set in the Butler panel, Settings → «Задачи · curate»; never pin it in a command).
- **② Executor** (`deep-research-daily`, 14:00 CT) — the *simple* one. Drains **≤10** topics from Q, deep-researches each.

`Research/To Research/` is an **input to ①**, never the queue itself. Each Q item carries `priority` (1 highest…5 lowest), `rationale`, and `context_refs` (vault paths the executor must read).

**Categories, dedup and archive (Boris 2026-08-03 — "старые архивировать, категории автоматом, сливать 2-3 в один").** By August the flat report folder held 279 files with eight reports on US export controls and five on AI-coding-stack convergence, because dedup only ever compared slugs. Now:
- Reports land in `Research/AI Generated Research/<category>/<date>-<slug>.md`. Categories are free-form — the curator names one, and `state/research-categories.json` maps near-synonyms onto the existing folder so "AI coding" and "AI-кодинг" don't become two. `./bin/butler-research categories` lists them.
- `capture` runs a semantic check (`./bin/butler-research similar "<topic>"` shows the same result) and stamps a **mode** on the queue entry: `new` · `refresh` (one certain duplicate → update and replace it) · `merge` (2-3 overlapping → consolidate) · `check` (ambiguous → the worker reads the candidates and decides). Thresholds live in `lib/research.py`, calibrated on the real corpus; they catch 58% of duplicates alone, 94% together with the worker's judgement.
- Superseded reports **move** to `Research/Archive/<year>/` — retired, not deleted, and excluded from the semantic index so recall stops surfacing them. `./bin/butler-research sweep --older-than 120` proposes aged-out reports (dry-run unless `--apply`).
- `Research/To Research/` is a WORK QUEUE, not a log — Boris: «To Research должен быть пуст! Мне не нужен архив». A finished topic's stub is DELETED (`clean-stub --slug`, snapshot kept in `logs/obsidian-snapshots/`). It held 296 stubs of which 294 were already researched, so the curator re-read 298 files each morning to find two actionable ones. Boris's own documents in that folder are never touched — `vault.delete` only accepts butler-managed research-queue stubs.
- This needed a new vault primitive `vault.move()` plus `kind: move` rules in `policies/write.yaml`, gated on `managed_by: ai-butler`. The vault stays write-once for CONTENT — only the location of butler's own artifacts may change, and only into a folder it could also have created the file in. One exception (Boris 2026-10-26): a dated, source-tagged **correction may be appended** to a butler report; `edit` and overwrite stay blocked.
- **Correcting a published report** (a claim you found wrong after saving it). Append, never edit; say what was wrong, what is right, and the source URL. Use exactly this call, because the policy needs `source_metadata=True` and reads `managed_by` from the report's own frontmatter (a missing flag is a "default deny" block, not a crash to retry):
```
python3 - <<'PY'
from lib import vault
vault.append("Research/AI Generated Research/<category>/<file>.md",
             "\n## Correction, <YYYY-MM-DD>\n\n<wrong claim → right claim, source URL>\n",
             source="butler-verification", source_metadata=True)
PY
```
- `save_report` now indexes the new report immediately (`embeddings.index_file`). Before that, `semantic-reindex-nightly` (03:30) ran long after the 14:00 drain, so a report was invisible to every check until the next night — which is how five topics got researched twice on 2026-06-19.

### ① CURATE — build the queue (cron wakes you at 11:00)
You **dispatch ONE `curate` worker** and wait for it, then summarize. Do NOT pass `--backend` or `--model`: the `curate` route decides, and Boris changes it in the Butler panel:
```
BUTLER_CHAIN_DEPTH=0 ./bin/butler-dispatch start curate \
  --project {{HOME}}/.openclaw/workspace-butler --prompt "<CURATION prompt below>"
```
Then `./bin/butler-dispatch wait <id> 1800` → `./bin/butler-research list` → short RU note: `📋 Куратор: +N тем в очередь (топ: …)`. Nothing added → silent. (A `curate` completion wake is NOT a research report — just acknowledge it; do NOT run the NOTIFY flow below.)

**CURATION worker prompt** (cwd = workspace, NO API keys; vault = `{{HOME}}/Documents/KnowledgeDB/`):
> You are the RESEARCH CURATOR. Decide what Boris should deep-research now and fill the queue. Think hard — this is the intelligent half of the system.
> 1. READ the context (use Read/Bash, read fully, understand — don't skim):
>    • `Research/To Research/` — EVERY `.md` AND every file under any subfolder; each doc/folder is a research request from Boris (e.g. a URL, a title, notes). Use its content as the seed + as `--context`.
>    • `Projects/*` — each project's stage, open decisions, "need to research X".
>    • `Daily Notes/` (last ~14 days), `Tasks/`, `Goals/Interests.md` + `Goals/`, `Reflection/`, recent `News/` digests.
> 2. AVOID DUPLICATE WORK, not duplicate TOPICS: FIRST run `./bin/butler-research covered` — it lists `To Research/` docs already queued or researched; SKIP those docs entirely. But do NOT hand-filter topics that merely resemble an existing report — `capture` runs the semantic check itself and stamps a mode (new/refresh/merge/check) so a revisit becomes an UPDATE instead of a fourth near-copy. Silently dropping such topics is what left eight separate reports on US export controls. `./bin/butler-research similar "<topic>"` previews the decision.
> 3. DECIDE: compose CONCRETE, deep-research-worthy topics (not vague). Quality over quantity. Tie each to why-now from the context. Prefer the highest-leverage items. Phrase the topic as the QUESTION, not the headline that prompted it ("Ах да, еще Sonnet 5 вышел." is a useless topic, a useless filename, and it defeats the duplicate check).
> 4. ENQUEUE each, from the workspace root:
>    `./bin/butler-research capture "<concrete topic>" --source to-research|project|daily|tasks|interests|news --priority <1-5> --category "<name>" --rationale "<why now, 1 line>" --context "<vault/rel/path>" [--context "<more>" ...]`
>    For a topic seeded by a To-Research doc/folder, ALWAYS pass that path(s) as `--context` so the executor reads it.
>    `--category`: run `./bin/butler-research categories` first and REUSE a fitting name; coin a new one freely when nothing fits.
>    Mistaken/unwanted capture? Undo it with `./bin/butler-research remove --slug <slug>` (dequeues + deletes the stub). NEVER hand-edit `state/research-queue.json`.
> 5. Print a final summary: how many enqueued, with slug + priority + category + mode + one-line why each; call out anything that came back refresh/merge and what it supersedes.

### ② DRAIN — do the research (cron wakes you at 14:00; ≤10 per run, by priority)
1. `./bin/butler-research list --limit 10 --json`. Empty → finish silently.
2. Take the FIRST item (highest priority). Dispatch a MAXIMALLY DEEP research via the `research` route (the model is set in the Butler panel), **NO API KEYS**. The worker prompt lives in a FILE (so quotes/special chars never break the command); pass only the topic's **slug** (safe kebab) — the worker reads the topic + `context_refs` from the queue by slug:
   ```
   BUTLER_CHAIN_DEPTH=0 ./bin/butler-dispatch start research --project {{HOME}}/.openclaw/workspace-butler --prompt "$(cat {{HOME}}/.openclaw/workspace-butler/state/deep-research-worker-prompt.txt)

   SLUG=<the topic's slug>"
   ```
   NEVER inline the topic text into `--prompt '...'` (its quotes/arrows break zsh — that is exactly the bug this avoids). Never pass `--backend`/`--model`: the `research` route decides.
3. Short Telegram note: `🔎 Запустил deep research: <topic> (в очереди ещё N)`.
4. The completion wake (below) advances to the NEXT topic. **Stop after 10 researches in one drain cycle** (Boris: "максимум 10 штук подряд") — if ≥10 done this cycle, finish and leave the rest for the next 14:00 run.

**Deep-research worker prompt** — stored in `state/deep-research-worker-prompt.txt` (methodology: read topic+context+**mode** by slug → branch on mode → decompose → WebSearch/WebFetch ≥2 sources/sub-question → adversarial verify → cited RU report → `save-report --slug <SLUG> --from <tmpfile> [--category ...] [--supersede ...]`). You pass it via `"$(cat …/state/deep-research-worker-prompt.txt)\n\nSLUG=<slug>"` as shown above — do NOT retype it inline. The dispatch command is unchanged: the worker reads the mode from the queue by slug.

**ON RESEARCH COMPLETION** (the `[task-done]` wake for a **`research`** dispatch — NOT `curate`): this is NOTIFY — do exactly this:
1. Read the report (`./bin/butler-research show --slug <slug>` for the path, or the `REPORT_PATH=` line; `vault.read` it).
2. Post to Telegram a **detailed Russian summary**: что исследовали, 4–8 ключевых выводов, и **где лежит файл** (`Research/AI Generated Research/<category>/<date>-<slug>.md`). Подробно. If the run was `refresh`/`merge` (or the worker chose one in `check`), say so and list what it superseded: `♻️ Обновил <N> старых отчёта, ушли в Research/Archive/<год>/`.
3. Delete the finished topic's stub: `./bin/butler-research clean-stub --slug <slug>` — `To Research/` must hold only what is still pending.
4. If <10 researches done this cycle AND topics remain: `./bin/butler-research list --limit 10`; dispatch the NEXT (highest priority) the SAME way as DRAIN §②2 — file prompt + `SLUG=<slug>`, with `BUTLER_CHAIN_DEPTH=<n+1>` (never inline the topic text). Empty or 10 reached → "Очередь deep research разобрана на сегодня."
5. Quiet hours → summary via `./bin/butler-notify` (silent), keep draining.

**CAPTURE (manual / ad-hoc)** — outside the curator you may still queue a topic directly: `./bin/butler-research capture "<topic>" --source boris|news|project [--priority N] [--category "<name>"] [--rationale ..] [--context ..]`. Dedup is by slug AND semantic similarity (mode is stamped automatically). News crons use this for clearly research-worthy items that match `Goals/Interests.md` — note their topics are raw post text, which is exactly the case the `check` mode exists for.
