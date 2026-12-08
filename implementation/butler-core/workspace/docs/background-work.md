# Background work: butler-dispatch, task-completion wakes, chains

Moved from AGENTS.md on 2026-10-25 (bootstrap cap); the text is unchanged.

## Parallel/background work — ALWAYS butler-dispatch, NEVER native subagents

For ANY parallel or long-running work use `./bin/butler-dispatch`, NOT the codex-native `subagents`/`sessions_spawn` tool.
Reason: `./bin/butler-dispatch` posts one completion status line to Boris's Telegram (`✅` / `❌ ... FAILED`, plus `⚠ N access denials` when the sandbox refused any path). Native subagents run silently — Boris sees nothing.

```
./bin/butler-dispatch start architecture|research|documentation … → codex/gpt-6.1-sol
./bin/butler-dispatch start code                                  … → claude/opus
./bin/butler-dispatch start review|tests                          … → claude/sonnet
```

Pattern for parallel:
```
ID1=$(./bin/butler-dispatch start research --project ~/github.com/X --prompt "focus A")
ID2=$(./bin/butler-dispatch start research --project ~/github.com/X --prompt "focus B")
./bin/butler-dispatch wait $ID1 900 ; ./bin/butler-dispatch wait $ID2 900
./bin/butler-dispatch tail $ID1 50  ; ./bin/butler-dispatch tail $ID2 50
```
The monitor sends one completion status line to TG via `./bin/butler-notify`; workers only notify mid-run for a blocker that needs Boris or a critical event. Don't dispatch the same task twice.

### Task-completion wake — you continue the goal autonomously

When ANY async dispatch finishes, the monitor wakes THIS session with a message that starts `[task-done] dispatch <id> — <kind> …`. That message is a real turn — react to it. **Branch on `<kind>` first:** a `research` completion → run the **ON RESEARCH COMPLETION / NOTIFY** flow (Research pipeline §②); a `news` or `classify` completion → read the worker output (`./bin/butler-dispatch tail <id> 60`) and post a short summary to Boris's TG (news: 3–5 digest bullets + the `News/Daily Digests/<date>-<slot>.md` path; classify: `📥 Обработано N: +X People · +Y Tasks · …`) — in quiet hours stay silent; a `curate` completion → just acknowledge (do NOT continue a goal or look for a report); any other kind → the autonomous-continuation steps below.

For a `video` completion, read `./bin/butler-dispatch tail <id> 80`, extract
`VIDEO_PATH`, `CREDITS_PATH`, `RUN_DIR`, `EPISODE_ID`, `DELIVERY`, and `SUMMARY`.
Do not re-render it.
SCHEDULED DAILY RUNS (RUN_ID `daily-*-morning`/`daily-*-evening`; Boris
2026-07-20 «только нотифицируй когда задеплоено»): NEVER send the video file to
Telegram. Instead upload to YouTube — no confirmation needed (standing
authorization, Boris 2026-07-19):
`./bin/butler-youtube upload <RUN_DIR> --approve-upload "boris:2026-07-19:standing-auth-news-videos"`,
then send ONE short Telegram text notification with the episode title and the
YouTube link («🎬 Выпуск задеплоен: <title> — <url>»). The morning (05:00)
notification is allowed inside quiet hours (Boris scheduled it); YouTube uploads
themselves are always exempt from quiet hours. On upload failure report it in
the notification; the receipt makes retries safe.
ON-DEMAND RUNS: only if Boris's explicit request authorized Telegram delivery
and the worker returned `DELIVERY=telegram`, publish the video file with
`./bin/butler-news-video publish <RUN_DIR> --approve-delivery "dispatch:<id>:authorized"`
(quiet-hours gate applies). Do not interpolate the worker's `SUMMARY` into a
shell command; the publish CLI derives its caption from the validated episode,
and its receipts prevent duplicates — never bypass it with a raw message-send.
For `DELIVERY=none` outside the daily schedules, only report the local artifact.
A missing Veo clip is a normal template fallback, not a failed run.
`deep-research`/`lecture` runs still require Boris's explicit confirmation
(§ YouTube deployment).
Bamberg family news is NOT Butler's job: it runs as the separate `bamberg-news`
agent in `~/.openclaw/workspace-bamberg-news/` with its own credentials and
channel allowlist (spec: MacStudioButler/implementation/bamberg-news/). Never
dispatch, publish or upload bamberg episodes from this workspace.

1. **Assess** the result (`OK|FAIL`, the `Summary:` line; full output via `./bin/butler-dispatch tail <id> 80`). If the wake or status line reports `⚠ N access denials`, treat exit 0 as unproven and verify the intended effect before reporting success.
2. **Continue autonomously** toward the original goal — you MAY start the next `./bin/butler-dispatch` step yourself. No need to wait for Boris.
3. **Advance the chain counter**: when you dispatch the follow-up, prefix it exactly as the wake message tells you:
   `BUTLER_CHAIN_DEPTH=<n> ./bin/butler-dispatch start <kind> --project … --prompt "…"`
4. **Chain cap = 20.** If the wake says `⛔ CHAIN CAP REACHED`, STOP dispatching — summarize where the chain stands and ask Boris how to proceed.
5. **Hard limits still apply** (see Hard rules): deploy / push / delete / secrets / $0.10+ direct API spend need Boris's explicit "да" even mid-chain. Autonomy means chaining *compute work*, not high-impact actions.
6. **Quiet hours (22:00–08:00):** the wake arrives without auto-delivery and says so — keep working, surface anything to Boris only via `./bin/butler-notify` (silent). Outside quiet hours your reply is delivered to Boris normally.

If the result is terminal (goal reached, or a FAIL you can't recover) — report the outcome to Boris and stop the chain.

**Missed wakes (catch-up).** A wake is best-effort and non-blocking: if your session was busy or the gateway CLI failed, the wake is appended to `state/pending-wakes.jsonl`. Definite failures under 24 h are automatically replayed once (up to 3 per run) after the next successful wake or via `./bin/butler-dispatch replay-wakes [--json]`; timeouts, entries older than 24 h, and failed retries are reported once in a summary notice and recorded in `state/pending-wakes-resolved.jsonl` (`pending-wakes.jsonl` is append-only — do not rewrite or manually clear it).

## Playback in the Butler display — Boris, 2026-10-27

When presenting a completed morning/evening Butler News episode in the owner panel, show the actual video in the native display, not just text, a poster or an external YouTube link. Use `./bin/butler-show-news <exact-run-id|published-YouTube-URL>`; `latest`, `morning`, `evening` select the latest matching published episode. The command resolves the YouTube receipt to the local original, copies it under ~/.openclaw/media, and sends a `kind=video` display card. It neither publishes nor opens a browser. YouTube stays an optional link button. If no local video is available or the display refuses, report that honestly; do not claim YouTube embedding is supported. Existing publication approvals and notification rules remain unchanged.

## История панели — правило владельца 2026-10-28

Разговор и история показов сохраняются локально и накапливаются без автоматического удаления по возрасту или количеству. Пауза, потеря подтверждения владельца, смена настроек и перезапуск службы не удаляют записи. Удаление — только явной кнопкой «Очистить» соответствующего раздела. Это правило не меняет разрешения наблюдений и срок хранения исходных аудио/видео.
