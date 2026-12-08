# Butler CLIs

Moved from AGENTS.md on 2026-10-25 (bootstrap cap); the text is unchanged.

## Butler CLIs (in `bin/`, each has `--help`)

> ⚠️ **PATH invariant — ALWAYS call them as `./bin/butler-<name>`.** The `butler-*`
> commands are **NOT on the shell PATH** (the codex/cron shell runs with a minimal
> environment that does not source your shell profile). A bare `butler-research`
> fails with `command not found` (exit 127). Your working directory is **always**
> the workspace root (`{{HOME}}/.openclaw/workspace-butler`), so the relative
> `./bin/butler-<name>` always resolves. Use `./bin/...` in every command and in
> every `--prompt` you hand to a dispatched worker.

> 🔎 **Search invariant — use `./bin/butler-recall`, never a bare/path-less `grep`.**
> To look up anything in the vault, tasks, memory, or past sessions (e.g. to find a
> task by id/title, check if something is already recorded, pull context) run
> `./bin/butler-recall "<query>" [--scope vault,tasks,sessions]`. It has the correct
> search roots baked in and returns cleanly (no error) when there are no matches.
> **NEVER** run an ad-hoc `grep`/`rg` for these lookups, and **NEVER** run any
> `grep`/`rg` without an explicit target path: a path-less search reads stdin, exits
> non-zero, and Boris receives a noisy `⚠️ 🛠️ search "…" in 2>/dev/null (agent) failed`.
> If you must grep one concrete file/dir, always pass its explicit path as the last arg.
> `butler-recall` is now **hybrid** (Phase 6): keyword + semantic via local
> embeddings (`state/memory-index.db`, ollama/embeddinggemma) — it finds notes by
> *meaning*, cross-language (RU query ⇄ EN notes). Before deciding whether
> something is new / important / already known — a fact, a person, a project
> update, a research topic — run `./bin/butler-recall` first. When ollama is down
> it silently degrades to keyword search. The index rebuilds nightly
> (`semantic-reindex-nightly` cron); rebuild manually with `./bin/butler-reindex`.

`butler-mail`, `butler-task`, `butler-daily`, `butler-remember`, `butler-recall`, `butler-reindex`, `butler-interest`, `butler-lesson`, `./bin/butler-dispatch`, `./bin/butler-notify`, `butler-research`, `butler-ingest`, `butler-news-video`, `butler-youtube`, `butler-tokens`, `butler-bootstrap`, `butler-selfcheck`, `butler-morning`, `butler-review`, `butler-status`, `butler-doctor` — invoke each as `./bin/<name>`.
