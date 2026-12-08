# Changelog — butler-core

Semantic versioning per package (DEC-040). Each entry names the migration wave and the decisions it implements.

## 0.23.0 — 2026-12-08 (Versioned Butler workspace, build-commit provenance, single deploy path & CI isolation)

- `butler-versioned-workspace-and-single-deploy-path` (`REQ-001`–`REQ-003`, `DEC-001`–`DEC-004`):
  - **Versioned Butler workspace (`workspace/`)**: imported and sanitized all live-only Butler `bin/` CLIs (34 scripts), `lib/` modules (26 modules, including BUG-028 `inbox.py`, BUG-035/BUG-044 `vault.py` with `expanduser()` vault path, and `youtube.py` Bamberg narration/tag fixes), 11 `docs/` playbooks, `AGENTS.md`/`CLAUDE.md`/`IDENTITY.md`/`SOUL.md`, `policies/{cost,safety,write}.yaml`, `config/model-catalog.json`, worker prompts, all 12 Butler OpenClaw cron prompts (including 9 previously inline-only SQLite cron texts), `tetyana-dyck/bin/tetyana-pr`, and workspace tests (`test_research_dedup.py`, `test_vault_report_correction.py`); kept credentials, private config (`USER.md`, `config/ai-settings.json`, `state/ingest-sources.json`), and mutable runtime data private; removed superseded `implementation/news-video/live-patches/`.
  - **Shared renderer & Bamberg edition settings (`implementation/news-video/`, `implementation/bamberg-news/`)**: consolidated Butler and Bamberg onto one tracked `news_video.py` with self-contained `news-video-edition/v1` edition settings (`edition.json`), explicit narration export `persona` resolution, unified `news-video-episode-v1.json`, and ported BUG-014 `SceneAudioTimelineTests`.
  - **Build-commit provenance & non-auto-activating policy config (`butler_core/_build_info.py`, `service.py`, `Makefile`, `deploy.py`)**: embed startup-cached `_release.json` commit metadata when built with `BUILD_COMMIT=<sha>`, expose `commit` in `Core.doctor()`, and ensure `deploy.py` stages `config-generated.json` without auto-activating policy configuration on existing state (`DEC-002`).
  - **Four-command production deployment & read-only drift framework (`implementation/deploy/`, `docs/DEPLOYMENT.md`)**: added single disjoint ownership manifest (`manifest.json`) and four commands (`deploy-butler-core`, `deploy-ambient-awareness`, `deploy-shared-assets`, `deploy-bamberg-edition`) with mandatory owner authorization, `git archive` commit-only export, dual `news_video.py` installation and independent drift checks, OpenClaw cron prompt sync/read-back verification preserving schedule & delivery (`DEC-003`), incomplete-deployment detection & recovery, and `--prune-leftovers` quarantine.
  - **Repository-isolated CI tests (`tests/`, `.github/workflows/ci.yml`)**: isolated all affected suites from live `~/.openclaw/workspace-*` and `/opt/miniconda3`, added `test_no_live_workspace_reads.py`, and wired workspace and deploy suites + `pyyaml`/`requests` into CI. Tests: `tests/test_build_info.py`, `tests/test_no_live_workspace_reads.py`, `workspace/tests/`, `implementation/deploy/tests/`.

## 0.22.0 — 2026-12-08 (Retention janitor, gateway log rotation/archive, weekly health & model-cost report)

- `butler-retention-janitor-and-weekly-health-and-cost` (`REQ-001`–`REQ-003`, `DEC-001`–`DEC-009`):
  - **SQLite schema v6 (`butler_core/store.py`)**: add durable `reporting_records`, `retention_pins`, `dead_letter_closures`, `retention_runs`, and `weekly_reports` tables.
  - **Scheduled retention janitor (`butler_core/retention.py`, `REQ-001`, `DEC-001`–`DEC-003`, `DEC-005`–`DEC-007`)**:
    - Covers all 10 owner-approved categories (`butler_runs`, `bamberg_runs`, `dispatches`, `media`, `release_backups`, `tmp`, `config_backups`, `butler_sessions`, `cli_images`, `delivery_dead_letters`) with canonical per-rule `approved_hash` verification, explicit owner-terminal activation (`butler-core retention activate`), and inactive-by-default rollout (`scenarios.retention.enabled = false`).
    - Preserves published videos and metadata while pruning build intermediates (`assets/`, `render/scenes/`, `render/attempts/`, expired `drafts/`) per `DEC-006`, enforces symlink containment, owner marks (`.keep`/`.butler-keep`/Finder tags/DB pins), active locks/PIDs/operations, and closed-from-closure dead-letter eligibility.
    - Applies Butler's 2 GB size cap exclusively to `butler_runs` oldest-to-newest after age-based cleanup, durably saves compact reporting records before deleting Butler runs, Bamberg runs, or dispatch folders (deferring deletion on write failure), and provides on-demand dry runs and deletion reports.
  - **Gateway log rotation & >=7d detailed log archive (`butler_core/gateway_logs.py`, `REQ-002`)**:
    - Copy-truncate rotation for `~/Library/Logs/openclaw/gateway.log` under sustained writes with bounded generations (`0o600`), plus incremental archiving of `/tmp/openclaw/openclaw-*.log` and `~/.openclaw/logs/openclaw-*.log` into a local `0o700`/`0o600` archive retained for >=7 days (default 14 days).
  - **Weekly health & model-cost report + Display adapter (`butler_core/weekly_report.py`, `butler_core/adapters/display.py`, `REQ-003`, `DEC-003`, `DEC-004`, `DEC-008`, `DEC-009`)**:
    - Scheduled Sunday 10:00 `America/Chicago` (plus on-demand CLI/RPC) delivering the identical 7-day period to both the Butler Display (`ambient.sock` with `replaces` retry) and owner Telegram (`kind="report"`).
    - Reports disk usage/free space, gateway restarts & causes (`unknown` when unrecorded), failed/empty cron runs, deduplicated dispatch & run outcomes (invariant across cleanup via `reporting_records`), live pending approvals and uncertain operations, long-running process memory, Claude public-rate spend estimates, and Butler-owned Codex observed usage with coverage gaps, zero-vs-missing distinction, and `cost: unavailable` (`DEC-004`).
  - **Codex dispatch usage capture & compatibility (`implementation/news-video/live-patches/lib/dispatch.py`, `butler_core/adapters/dispatcher.py`)**: parse `tokens used` from Codex `stderr.log` (and JSON fallback) into `result.json` (`total_tokens`, `usage_status`, `cost_status="unavailable"`, `estimated_cost_usd=None`), forward usage metadata into `DispatchAdapter`, and restore literal `~` paths in `ALLOWED_PROJECT_ROOTS` so `WorkTasks.projects()` parses cleanly.
  - **Deploy & CLI (`config.py`, `service.py`, `server.py`, `cli.py`, `deploy.py`)**: add `retention`, `gateway-logs`, and `weekly-report` CLI/RPC commands and `wave_retention_and_reports` while preserving owner-activated `backburner`/`retention` overrides across deployments. Tests: `tests/test_retention.py`, `tests/test_gateway_logs.py`, `tests/test_weekly_report.py`, `tests/test_retention_and_reports_integration.py`, `implementation/news-video/tests/test_codex_usage.py`.

## 0.21.0 — 2026-12-08 (OpenClaw v2026.12.4 gateway upgrade, Node 24 runtime, SQLite cron, bridge 0.1.1)

- `openclaw-gateway-upgrade-with-a-patch-inventory` (`REQ-001`–`REQ-003`, `DEC-001`–`DEC-003`):
  - `butler-core-bridge` `0.1.1` (`bridge/index.js`, `bridge/lib/telegram.js`): remove retired `openclaw/plugin-sdk/telegram-account` import in favor of local `resolveTelegramToken()` compatible with OpenClaw `v2026.12.4` and `v2026.5.27`.
  - Node 24/26 runtime discovery (`butler_core/runtime.py`, `native/launcher.swift`): prefer Tier 1 NVM Node `v24.16+` / `v26.1+` over Tier 2 `v22.*` so `openclaw@2026.12.4` runs cleanly without Homebrew dylib breakage.
  - `GatewayControl.running_jobs()` (`butler_core/adapters/gateway.py`): add read-only fallback to `~/.openclaw/state/openclaw.sqlite` (`cron_jobs.state_json`) when legacy `cron/jobs-state.json` has been migrated to SQLite in `v2026.12.4`.
  - Companion gateway upgrade tooling (`implementation/gateway-upgrade/`), updated WhatsApp passive/ghost patch (`implementation/whatsapp-ingest/` for `v2026.12.4` `dist/.setup/` layout), and Architecture v2 Phase 0 documentation updates. Tests: `tests/test_runtime_config.py`, `tests/test_channel_watchdog.py`, `bridge/test/bridge.test.js`, `implementation/gateway-upgrade/tests/`, `implementation/whatsapp-ingest/tests/`.

## 0.20.1 — 2026-12-07 (vault pre-image, zero-token maintenance, startup & inbox growth)

- BUG-044: guard vault reconciliation against overwriting later edits with stale content. `VaultAdapter.reconcile` now returns `UNKNOWN` when `core-check` reports `unknown` or `pre_image_matches: false` (and applies defense-in-depth for unpatched `edit` writes without verified pre-image). Ships assertion-guarded patch `workspace/patches/vault_reconcile_preimage.py` for installed `lib/vault.py` (orthogonal to BUG-035) that records target `pre_image` (`exists`, `sha256`) in `write_spec()` and checks it in `core_check()`. Tests: `tests/test_vault_reconcile_patch.py`.
- BUG-037: move deterministic lesson maintenance out of LLM cron turns into `butler-core` `System3` (`refresh_context()` daily `butler-bootstrap` and `decay_lessons()` weekly `butler-lesson decay --days 30` + `butler-bootstrap`, zero LLM tokens, tracked in `meta` with `system3:maintenance` alarms and diagnostics). Ships assertion-guarded `workspace/patches/retire_noop_crons.py` (read-only check by default; backup + `openclaw cron rm` with `--apply`) to retire the three token-burning cron jobs (`Memory Dreaming Promotion`, `lessons-daily-auto-confirm`, `lessons-weekly-decay`). Tests: `tests/test_cron_maintenance.py`.
- BUG-028: move System 1 ONNX shadow model loading off the synchronous `daemon.build()` startup path onto a non-blocking background thread after `core.sock` opens (`system1.lazy_load()` / `RouterModel.start_loading()`), add UTC ISO `ts` and `phases_ms` (`build`, `server`, `recovery`) to `core.log` events, and add schema v5 lookup indexes (`reconciliations(operation, at)`, `task_history(task)`, `cron_runs(job, status)`). Ships assertion-guarded patch `workspace/patches/inbox_bounded_buffer.py` for installed `lib/inbox.py` that streams JSONL line-by-line, caches keys and unadmitted state by `(st_ino, st_mtime_ns, st_size)` (0 full-file reads steady state), and auto-prunes processed rows older than 7 days in `mark_processed()`. Tests: `tests/test_startup_and_inbox_growth.py`.

## 0.20.0 — 2026-12-07 (gateway, dispatch, watchdog, and runtime config fixes)

- BUG-033: the channel watchdog no longer repeats ineffective gateway restarts or resets its cap on crash-loop flaps. A channel is restarted at most `channel_watchdog.max_restarts` times (new key, 1..10, default 1) per incident; `unhealthy()` also treats `connected: false` (when present) as unhealthy, and recovery requires continuous healthy polls for `grace_minutes` (tracked via persisted `healthy_since`) before sending `"✅"` (reporting true downtime `healthy_since - since`) and clearing incident state (`since`/`alerted`/`attempts`/`reasons`/`healthy_since`). A brief flap clears `healthy_since` without sending `"✅"` or resetting `attempts`; once every stuck channel uses its restarts the owner gets one notice that automatic restarts stopped. Tests: `tests/test_channel_watchdog.py`.
- BUG-032 (diagnosis part): the reason the gateway reports for a stopped account (`lastError`, else `lastDisconnect.error` or its status; a logged-out account says so) is masked, shown in watchdog alerts (`whatsapp:default (причина: status=405 Method Not Allowed)`) and written to diagnostics as `watchdog.channel.reason` once per change, so outage causes outlive the gateway's two-day detail logs. `Diagnostics.mask()` exposes masking to callers. Upstream WhatsApp 405 provider/version upgrade is tracked separately (`openclaw-gateway-upgrade-with-a-patch-inventory`).
- BUG-041: the dispatch monitor records access-denial evidence for every run (`result.json` and `meta.json` field `denials`: count + up to five masked distinct paths for `PermissionError` / `Operation not permitted` / `Permission denied`; echoed source code and bare phrases excluded). The final status line shows `⚠ N access denials (paths)`, the butler wake message warns the status does not prove the effect, and `DispatchAdapter` carries validated `denials` into the operation result (covered on CI by `DispatchAdapterDenialsTest`). Worker exit code and vault write-approval rules stay unchanged.
- BUG-038: one status line per dispatch. The monitor sends a single completion line (`✅ kind (id) done in Ns`, or `❌ kind (id) FAILED — exit N | timeout after Ns | monitor crashed: … after Ns`) and no start line; `NOTIFY_PREAMBLE` stops requesting start/milestone/end messages and asks workers to notify only for blockers or critical events. `live-patches/AGENTS.md` and `CLAUDE.md` updated to match.
- BUG-030: dropped butler wakes are replayed by the owner's rule (2026-11-10): a definite failure (gateway CLI exit, skipped while another wake ran, crash) under 24 h old is retried once (at most three per run) after the next successful wake or via `butler-dispatch replay-wakes [--json]`; timeouts, entries older than 24 h, and failed retries are reported once in a summary notice and never retried; a busy gateway leaves entries open. `state/pending-wakes.jsonl` stays append-only, outcomes go to `state/pending-wakes-resolved.jsonl`, and `wake-replay.lock` prevents duplicate sends.
- BUG-043: (1) Centralize Node binary path, home directory, and owner Telegram ID via shared `~/.local/share/butler-core/runtime.json` (`schema: 1`, mode `0600`, written atomically by `deploy.py:write_runtime_config()`; `butler_core/runtime.py`, `butler_ambient/runtime_config.py`, Swift `launcher.swift` in both packages, and workspace/news-video/bamberg-news/whatsapp-ingest scripts), with env overrides (`BUTLER_RUNTIME_CONFIG`, `BUTLER_NODE_BIN`, `BUTLER_OWNER_TELEGRAM_ID`), strict executability/schema/nested-dict validation, NVM v22 self-healing fallback, and `Path.home()` / `homeDirectoryForCurrentUser` — zero hard-coded `v22.22.3`, `/Users/boris`, or owner Telegram ID literals remain in non-test production sources. (2) Wake-path/notification/replay/usage failures log to `~/.openclaw/wrappers/locks/notify-failures.log` (stderr fallback) instead of being swallowed. (3) The OpenAI key in `news_video.py` is passed only in the speech subprocess's own `env` instead of mutating `os.environ`. Tests: `tests/test_runtime_config.py`, `news-video/tests/test_secret_scope.py`, `news-video/tests/test_runtime_config.py`.
- BUG-031: cache `gateway` and `ambient` caller classification per process incarnation using macOS `LOCAL_PEERTOKEN` `(pid, pidversion)` (`CLASS_TTL = 3600.0` s, max 64 entries) instead of spawning `/bin/ps` on every socket connection; `terminal`/`local` callers remain uncached, and injected test classifiers stay uncached unless `cache_classes=True`. Tests: `tests/test_caller_cache.py`.
- BUG-035: ship an assertion-guarded patch script for installed `lib/vault.py` (`workspace/patches/vault_delete_managed_by.py`; check by default, `--apply` backs up and replaces atomically) so `delete()` reads `managed_by` and `type` from the target's frontmatter before routing through the core (matching the owner's existing allow rule for butler-managed `research-queue` stubs) and fixes the `_audit()` `action` keyword `TypeError`. Tests: `tests/test_vault_delete_patch.py`.
- BUG-036: update the `project-digest-daily` prompt (`workspace/state/project-digest-daily-cron-prompt.txt`) and playbooks (`live-patches/AGENTS.md`, `CLAUDE.md`) to end an empty-buffer day with `NO_REPLY` instead of an empty turn, so the gateway records `ok` with nothing delivered instead of `Agent couldn't generate a response`. Tests: `tests/test_cron_prompts.py`.
- BUG-039: keep `needs_reconciliation` operations visible and recheck them safely. (1) Daily attention digest adds a repeating `"Результат неизвестен"` section with `/resolve_<id>_done|notdone <что проверено>` commands (up to 10 + CLI hint for overflow). (2) Bounded `reconcile-recheck` scheduler (10 m, 1 h, 6 h, 24 h) closes an operation as `succeeded` only on adapter `DONE` proof, records `not_done`/`unknown` without retrying, and skips `reconcile: owner` kinds (`mail.scan`). (3) Vault adapter preserves exit code and message detail on check failures. Uncertain deliveries stay terminal and the OpenClaw gateway failed queue stays upstream by decision. Tests: `tests/test_unresolved_operations.py`.

## 0.19.1 — 2026-11-20 (sandboxed worker Mail.app proxy)

- Codex workers run inside macOS Seatbelt (`--sandbox workspace-write`), which denies `com.apple.hiservices-xpcservice`, LaunchServices/Apple Events, and `sysmond` (`pgrep`), causing `osascript` Mail queries to fail with `Connection invalid; The variable accounts is not defined. (-2753)` and `pgrep -x Mail` to falsely report Mail.app closed.
- Add a typed, allowlisted `mail.query` RPC on the core socket (`server.py`, `service.py`, `adapters/mail.py`) so sandboxed local callers reach Mail.app through the unsandboxed `ButlerCore.app` daemon (`BUTLER_MAIL_DIRECT=1` prevents recursion) while keeping Codex's `workspace-write` filesystem sandbox intact.
- Workspace `lib/mail.py` and `bin/butler-mail`: detect Seatbelt / XPC Apple Events blocks, transparently proxy structured Mail operations (`running`, `status`, `folders`, `headers`, `list_messages`, `unread`, `mark_read`, `scan`, `read_body`, `open_reply`, `capture_outgoing`, `find_sent`) through `butler-core`, fix `mail_running()` sandbox false-negative, classify `Connection invalid` / `-2753` / `hiservices-xpcservice` as `MailAppUnavailable`, and add first-class `unread` and `mark-read` subcommands.

## 0.19.0 — 2026-11-10 (channel watchdog)

- BUG-016: channel watchdog (`channels.py`, scheduler entry `channel-watchdog`, every 120 s). An enabled, configured account that is not running for 10 minutes (`channelAccounts` of `openclaw channels status --json`, Telegram and WhatsApp) is reported to the owner (`alert` delivery, keys `channel-watchdog:*`, core alarm `channel:<channel>:<account>`) and the gateway is restarted with `openclaw gateway restart` — only while no cron job has `runningAtMs` set in `~/.openclaw/cron/jobs-state.json`, and at most once per 60 minutes. A postponed restart says why in the alert and happens on the first poll after the obstacle is gone; an unreadable cron state blocks it. If the channel is still stopped after a restart the owner is told once per restart; a recovery is reported with its downtime; a blip shorter than the grace period is never mentioned. A gateway that does not answer for 10 minutes is reported, not restarted (launchd owns that). State is kept in `meta` (`channel_watchdog`) and survives a restart of the core.
- BUG-016: new optional config section `channel_watchdog` (`restart` bool, `grace_minutes` 1..1440, `cooldown_minutes` 5..1440); defaults true / 10 / 60. `restart: false` keeps the alerts and disables the automatic restart.
- BUG-016: new adapter `adapters/gateway.py` (`GatewayControl`: channel status, restart, running cron jobs) so that `channels.py` stays free of the CLI (boundary map: one new entry, no existing rule relaxed).

## 0.18.0 — 2026-11-10 (ops log audit fixes)

- BUG-025: the bridge plugin is dormant outside the gateway process. OpenClaw loads every plugin into every `openclaw` command, and in those short-lived CLI processes the bridge said hello to the core, was refused (`bridge.hello is not available to local callers`) or timed out, and logged a warning that looked like an outage (29 in two days). `index.js` now registers nothing unless the process is `openclaw gateway [--port N]` or `gateway run` (`bridge/lib/process.js`). Bridge version unchanged (0.1.0).
- BUG-025: the bridge logs a core outage once when it begins, once every ten minutes while it lasts, and once when the core answers again (with the number of failed calls), instead of one warning per failed call; `stats.unreachable` still counts every call.
- BUG-025: the core records an `rpc.slow` diagnostic when the caller lookup (a `/bin/ps` start on every connection) takes longer than 0.5 s, or a `bridge.*` call takes longer than 0.5 s to handle. Three bridge timeouts coincided with the 6-hourly backups (each 4-5 minutes, 30,000 files) and nothing on the core side could say whether it was slow; this is evidence for the next occurrence, not a fix.
- BUG-021: operations that wait for approval longer than `approval.expire_days` (default 7, validated 1..90) are ended: state `cancelled`, reason `expired: no approval within N days`, diagnostics `approval.expired`; they are never executed and can no longer be approved. New scheduler entry `approval-expiry` (every 10 minutes) and `Core.expire_stale_approvals()`. Deploy note: on the first run everything older than the limit is ended at once (2026-11-10: 89 of 124 waiting operations, 85 `vault.write_confirmed` and 4 `youtube.publish`).
- BUG-021: the daily `attention` digest now also lists the operations waiting for approval (oldest ten, the total, age in days, and the `/approve_…` and `/reject_…` commands that answer each) and, once, those that expired without running, grouped by kind. New `butler-core pending` command and `approval.pending` server method return the full structured list.
- BUG-022: an approval request whose delivery outcome is `uncertain` is now sent once more as a new delivery (idempotency key `<original>:resend`) that begins with a possible-duplicate note, and only while its operation still waits for the answer. It is the one kind that is resent, because the operation waits for it indefinitely; every other uncertain delivery stays unsent, as before.
- BUG-022: new `attention` module and a 10-minute scheduler entry. Once per local day, outside quiet hours, the core sends the owner one `digest` message (key `attention:<date>`) that lists deliveries whose outcome nobody could confirm ("доставка не подтверждена"), newest since the last digest the owner received; imported history and approval requests are not listed; another persona's text is never shown. Nothing is sent when there is nothing to report.
- `Delivery.rule()` and `Delivery.quiet()` expose the delivery settings so that `attention` needs no import of `delivery` (boundary map: one new entry, no existing rule relaxed).
- Workspace only, no core release (BUG-019): `wait_for_quiet` treats an ambient service that the owner has paused (`enabled` false) as quiet and returns, instead of raising `background-analysis-paused`. The nightly semantic reindex failed every night while observation was paused although reindexing notes is not capture and there is no live hearing to yield to.
- Prepare the workspace semantic reindexer to publish a rebuild in one SQLite transaction, preserving the previous index if a file is skipped or an embedding fails. Concurrent index writers may wait while a rebuild runs.
- BUG-026: every `todoist.comment` operation ever submitted (4) was refused with INVALID_ARGUMENT_VALUE. Todoist no longer accepts the Sync `note_add` command, with either `item_id` or `task_id`, on any open task (measured against the service on 2026-11-10; the other Sync commands work). The adapter now adds a comment with `POST /comments`. That request has no command uuid, so an unknown outcome is reconciled by reading the task's comments back before any retry, as before. The test double accepted `note_add`, which hid the bug; it now refuses it like the service.

## 0.17.1 — 2026-10-27 (conversation learning report)

- Count labelled decisions with an unknown acceptance outcome in the report's unknown total and share, and distinguish these from unlabelled decisions (REQ-061).

## 0.17.0 — 2026-10-27 (Back Burner nightly research)

- Workspace only, no core release: `wait_for_quiet` (the pause before each embedding batch) tolerates up to four late answers in a row from the ambient service before reporting `background-analysis-status-unavailable`; one answer slower than 0.5 s under speech analysis no longer aborts a nightly reindex. `bin/butler-reindex` runs on the miniconda interpreter (the agent shell's `python3` has no numpy; failed run of 2026-10-27 03:30).

- Add the `backburner.cycle` operation: one tracked, detached night cycle (adapter `backburner`) that runs every due research folder through `lib.backburner`, with the identity check, stop-on-cancel and no-restart rules of the dispatcher.
- Schedule it once per local day between the configured start and last-start times from the new `backburner` configuration section (`time`, `last_start`, `zone`, `max_runs`); the schedule is passed on to the cycle. The scenario switch `backburner` ships OFF.
- Raise alarms `backburner:cycle` (a failed or interrupted cycle) and `backburner:folders` (folders failing three nights in a row); each clears on the next good cycle.
- Hold the harness's `research` notes outside quiet hours with a daily cap (delivery initiative kind `research`).
- Workspace harness only, installed without a core release (DEC-006): a run that speaks also shows one card on the Butler display through the ambient service socket, redrawing the folder's earlier card (`replaces`) and shown again as a new card when the display has forgotten it. Text the worker wrote is escaped so it cannot become a link or other markup on the display. A display that is down or refuses the card is recorded as `display_error` and never fails the run; the Telegram note is still sent.

## 0.16.0 — 2026-10-26 (voice dialogue support)

- Extend metadata-only feedback and learning receipts to bind voice turns, corrections, decisions and rule revisions.
- Keep transcript-derived private material subject to the established retention and workspace boundaries; publish canonical rules through the existing rule store.
- Bound and stage semantic-index rebuilds so an incomplete rebuild cannot replace the last complete generation.

## 0.14.1 — 2026-10-26

- Bound semantic-index windows even for a multi-megabyte single paragraph, preserve source coverage/line references, and limit repeated heading metadata in embedding inputs.
- Rebuild the eligible-vault index in private staging storage before publishing a complete generation.

## 0.14.0 — 2026-10-25 (conversation feedback)

- Add canonical vault rules, stable revisions, idempotent write receipts, generated read-only lessons, scope selection and deletion manifests (DEC-071).
- Separate expiring private episode text from backup-safe decision, annotation, application and evaluation metadata. Keep no feedback audio.
- Evaluate false interventions and missed addresses separately, reject session leakage and unmeasured activation, and record reversible activation and rollback.
- System 3 requires application evidence for compliance; repeated complaints alone remain unknown. Export summaries omit identifying references and private text.
- Align System 3 with the background runner's 8K context, bound generated output, and defer/cancel analysis for live speech or Full Pause without losing its retry schedule.

## 0.12.0 — 2026-10-24 (W11, System 3)

- System 3 (REQ-027): every six hours, never during a Full Pause, the core asks the local model why the owner reacted (pause, «не мне», rejected approval, silence request, complaint…) using metadata of the preceding window only, and keeps the answer as a lesson candidate with provenance and confidence; repeated signals merge into one candidate. An unclear cause earns the owner one short question (at most two a week, outside quiet hours); the answer is evidence. Confirmed lessons are exported into the persona's `butler-lesson` store (DEC-058) and removed when retired; a daily compliance check counts the same signal after confirmation and raises an alarm and an owner notice at three. `butler-core lessons list|get|confirm|retire|delete|correct|answer|analyse`. De-identified summaries are kept for System 2 clustering (DEC-059). Feedback kinds gain `consent_revoked`, `silence_request` and `not_addressed`.
- ConfigVersion 11: the `system3` switch on.

## 0.11.0 — 2026-10-24 (W10, part 1)

- System 1 shadow runs on the local `s1-llm-auto-router` ONNX model (DEC-057): every message routed to System 2 is also classified locally (category and difficulty, a few milliseconds on the CPU) and the prediction is recorded next to the actual route; it never acts. `doctor` shows the model's health and the shadow report.
- `butler-core admin restore <empty dir> --state <scratch>`: the timed disk-loss drill from the newest Storage0 generation (REQ-025).

## 0.10.0 — 2026-10-24 (W9)

- `github.pr` (persona tetyana-dyck, export repository→github): the workspace's new `tetyana-pr` wrapper pushes the feature branch, opens the pull request and arms squash auto-merge as one operation keyed by branch and head commit; a lost answer is settled from GitHub's pull request list before any retry, so no second pull request is opened. The wrapper enforces the hard invariants (feature/chore/fix branches only, never main, never --admin). ConfigVersion 10: the `github` switch on.

## 0.9.0 — 2026-10-24 (W8)

- ConfigVersion 9: the `observation` and `voice_tasks` switches on. The ambient module (0.3.1) reports every released observation as an ingest event under a stable key (source, span, fact counts and kinds; never the facts) and the owner's signals — full pause, resume, revoked consent, silence request — as feedback events, through a local outbox that survives a core outage. Owner-confirmed voice jobs now start through the core.

## 0.8.0 — 2026-10-24 (W7)

- ConfigVersion 8: the `ingest` switch on. The workspace inbox buffer (userbot, WhatsApp, `butler-inbox add`) admits every buffered message to the core's ingest store under its stable message key as a `raw_local_only` event with metadata only (platform, chat, size, direction); the text stays in the local buffer. A core that does not answer leaves the row marked unadmitted and the next buffer or `pending` call catches up; processed messages are recorded as `message.processed`.

## 0.7.0 — 2026-10-24 (W6)

- Operation rules may name `sources`; submission checks each at the search boundary (REQ-023), so a persona reads or writes only the sources it is scoped to.
- `vault.write` and `vault.write_confirmed` apply a write the workspace's vault library decided on: the content lives in a spec file whose checksum the operation and the owner's approval carry; the core runs `lib.vault core-apply` (policy, schema, snapshot and audit stay in the library) and settles a lost answer with `core-check` before any retry.
- `knowledge.recall` records a search before it runs; the `butler-recall` output names each hit's provenance (canonical owner statement, human note, model inference, session transcript, semantic match).
- ConfigVersion 7: the `vault` and `knowledge` switches on.

## 0.6.0 — 2026-10-24 (email digest and approved replies)

- The core schedules `mail.scan` at the configured local times (`mail.times`, default 08:30 and 17:30 America/Chicago), one operation per slot; the workspace's `butler-mail` reads every Mail.app account, classifies locally and returns the digest, which the core delivers as a `digest` initiative message. A reading that fails raises the `mail:reading` alarm; the next slot clears it.
- `mail.reply` needs the owner's bound approval; the send goes through Mail.app's reply from the receiving account and a lost outcome is settled from the Sent mailbox (10-minute grace) before any retry.
- Configuration gains a `mail` section; ConfigVersion 6 turns the `mail` switch on.

## 0.5.0 — 2026-10-24 (W5)

- YouTube uploads are core operations (`youtube.publish_news` under the standing authorization, `youtube.publish` with the owner's bound approval, DEC-064). The core runs the workspace's `butler-youtube` with the persona's own credentials directory; a lost outcome is settled from the channel's uploads (`butler-youtube find`) before any retry, so a video is never uploaded twice. Bamberg News publishes through the same path with its own credentials.
- Export operations (`export.narration.openai`, `export.narration.edge`, `export.voice-note`) record the policy decision before narration or a voice note leaves the machine; `news_video` renders with the offline macOS voice when the export is refused or the core is unreachable, and `transcribe-via-openai` sends nothing without the record.
- ConfigVersion 5: the `youtube` and `exports` switches on.

## 0.4.0 — 2026-10-24 (W4)

- Todoist writes are core operations through the `todoist` adapter: create, update, close, reopen, comment, delete and bulk import. Each runs as a Sync command whose uuid derives from the operation id, so Todoist never executes it twice; an unknown outcome is reconciled from the task itself (found by content and placement, by state, by absence, by comment text).
- Delete and bulk import need the owner's approval; the Butler task library reports the pending approval as one line and never repeats the request.
- ConfigVersion 4: the `todoist` switch on.

## 0.3.1 — 2026-10-24

- `delivery.list` includes each delivery's text, so the owner panel can show the notices Butler sent.

## 0.3.0 — 2026-10-24 (W3)

- Owner notices from any local program go through core delivery: `notify` on the socket, `butler-core notify` and `Client.notify`. Status lines are silent; quiet hours, initiative limits and the no-blind-repeat rule apply to every notice (REQ-024).
- A delivery may carry a file: the file is copied into private state at enqueue and removed when the delivery ends. The core sends it through the Telegram Bot API with the account's own token, resolved at send time and never stored (DEC-063).
- `delivery.import` (terminal only) and `delivery.list`; the deployment imports the gateway's failed queue read-only, refusals as `failed`, everything else as `uncertain`.
- `butler-core switched <scenario>` reads the switch file offline, for shell callers.
- The bridge's 60-second configuration refresh counts as its liveness signal, so `doctor` no longer reports a stale bridge between messages.
- ConfigVersion 3: the `delivery` switch on.

## 0.2.0 — 2026-10-24 (W2)

- Coding dispatches (`dispatch.codex`, `dispatch.claude`) and owner-confirmed voice jobs (`voice.codex`, `voice.claude`) are tracked operations through the `dispatcher` and `voice-tasks` adapters. The caller-chosen job id makes retries, reconciliation and recovery find the existing job instead of starting a second worker.
- A worker that ends without a result is reported to the owner as interrupted and never restarted automatically; stopping a worker kills only a process whose command line still names the job and reports partial changes.
- Workers start with a minimal environment and receive no credentials from the core.
- The switch file `switches.json` is written on every activation and at start, so a switched CLI knows its path while the daemon is down; switched CLIs wait up to 30 s for the core and then refuse (DEC-061).
- `operation.get` finds an operation by its idempotency key; `admin activate` leaves an unchanged configuration alone (DEC-060).
- ConfigVersion 2: W2 operations and grants, the `dispatch` switch on, `voice_tasks` off until the ambient launcher ships, Bamberg News export grants (DEC-062).

## 0.1.0 — 2026-10-24 (W0, W1)

- Core daemon, contracts v1, store, admission, tasks, operations, policy, approvals, delivery, configuration, diagnostics, Storage0 backup, cron accounting, System 3 feedback capture, socket API, CLI and the `butler-core-bridge` 0.1.0 gateway plugin.
