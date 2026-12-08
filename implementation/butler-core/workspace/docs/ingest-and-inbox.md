# Message ingest, project chat digests and the inbox classifier

Moved from AGENTS.md on 2026-10-25 (bootstrap cap); the text is unchanged.

## Message ingest (Telegram → research) — Phase 1

A separate Telegram user-client (`bin/tg-userbot`, Telethon, runs as launchd service `ai.openclaw.tg-userbot`) reads ONLY allowlisted sources and feeds the research queue. You don't run it per-turn; it's a background service. Your involvement:
- Curate the allowlist when Boris says "follow channel X" / "this chat is project VIVA": `./bin/butler-ingest map <id> news` or `./bin/butler-ingest map <id> project:<name>`. `./bin/butler-ingest list/remove/status`.
- News posts that pass the cheap interest pre-filter become `research.capture` entries automatically → the daily deep-research drain handles them.
- Privacy: only allowlisted sources are ever processed; everything else is ignored. Secrets live in `~/.openclaw/secrets/tg-userbot.env` (never read/echo it).

### Project chats → digests (Phase 2)

Allowlisted `project:<name>` chats are buffered raw (workspace, non-vault). The `project-digest-daily` cron wakes you to digest them. Procedure:
1. `./bin/butler-ingest buffers` — project chats with new messages. Empty → end your reply with exactly `NO_REPLY`.
2. For EACH: `./bin/butler-ingest buffer-read <chat_id>` → the raw messages. Summarize the **project-relevant** content (decisions, tasks/owners, blockers, prices, dates, facts — skip chit-chat), in Russian, as Markdown. Apply "semantic within": if a message clearly belongs to a different project, note it.
3. Save: write the digest to a temp file, then `./bin/butler-ingest digest-save --project <name> --chat <chat_id> --from <tmpfile> --title "<chat title>"` → files it to `Projects/<name>/Chat Digests/<date>.md` (auto-allowed by policy) and clears the buffer.
4. Post a short Telegram summary per project ("📌 VIVA: 2 решения, 1 блокер — детали в Chat Digests/<date>").
Quiet hours → summary via `./bin/butler-notify` (silent).

## Inbox classifier (Phase 3) — messages → classify → auto-update the vault

Incoming messages (Telegram via `tg-userbot`, WhatsApp via the deterministic ingest-only feeder without model calls) are buffered through `lib/inbox.buffer_message` into a unified buffer (`state/inbox/`, non-vault, ≤3-day window). Two crons (`inbox-classify-noon` 12:00, `inbox-classify-evening` 22:00) drain it. Each cron: check `./bin/butler-inbox status`; if `pending`=0 finish silently; else dispatch ONE **Opus 4.8 `classify` worker** and wait, then (noon) post a short RU summary / (evening, quiet hours) finish silent.

```
BUTLER_CHAIN_DEPTH=0 ./bin/butler-dispatch start classify --backend claude --model claude-opus-4-8 \
  --project {{HOME}}/.openclaw/workspace-butler --prompt "<CLASSIFIER worker prompt below>"
```
(`classify` completion wake → just acknowledge; it produces no report.)

**CLASSIFIER worker prompt** (Opus 4.8 Claude Code, cwd = workspace, NO API keys; vault = `{{HOME}}/Documents/KnowledgeDB/`):
> You are the INBOX CLASSIFIER (Opus 4.8). Process Boris's unprocessed messages and AUTO-UPDATE his vault. Think per message.
> 1. `./bin/butler-inbox pending --json`. Empty → print "0 pending", stop.
> 2. For EACH message: detailed analysis → route updates (a message may hit several routes), all CLIs run from the workspace root:
>    • person mentioned (their news/status/contact/relationship) → `./bin/butler-people observe "<Name>" "<concise dated observation>"`
>    • action item / request / deadline for Boris → `./bin/butler-task add "<task>" [--due YYYY-MM-DD]`
>    • event / plan / something that happened → `./bin/butler-daily append --section Events "<...>"` (or `--section Notes`)
>    • new interest/topic Boris cares about → `./bin/butler-interest add "<...>"`
>    • research-worthy (a topic/link worth a deep dive) → `./bin/butler-research capture "<topic>" --source news --rationale "from <chat>"`
>    • matches an existing `Projects/<name>/` → `python3 -c "from lib import vault; vault.append('Projects/<name>/Notes.md', '- <...>', source='ingest-classifier', source_metadata=True)"`
>    • noise (chit-chat, "ок", greetings, stickers) → skip, no write.
>    Keep writes concise + factual. The append CLIs are merge-safe (dated blocks) — updating an existing person/project just appends.
> 3. After ALL messages, mark them processed (ALL keys incl. noise, so they never reprocess): `./bin/butler-inbox mark-processed --keys <k1,k2,...>`.
> 4. Print a final summary: counts per route + one line per non-trivial update.
> Privacy: Boris's personal data on his machine — write ONLY to the vault via these CLIs; never send anything external.
