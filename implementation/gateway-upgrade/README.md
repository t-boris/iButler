# OpenClaw Gateway Upgrade Tooling (`v2026.5.27` → `v2026.12.4`)

Reusable scripts, patch inventory, configuration version-control guards, and timed restoration checklist implementing `docs/features/openclaw-gateway-upgrade-with-a-patch-inventory` (`REQ-001`–`REQ-003`, `DEC-001`–`DEC-003`).

## Components

| File | Responsibility |
| --- | --- |
| [PATCH-INVENTORY.md](PATCH-INVENTORY.md) | Evidence-backed inventory of all 14 local patches and config deviations with `retain` / `adapt` / `retire` dispositions |
| `version_config.py` | Initializes and verifies `~/.openclaw/.git` with strict `.gitignore`, executable `pre-commit` secret guard, deterministic `openclaw.sanitized.json` mirror, and zero-leak scan |
| `apply_config_patches.py` | Post-doctor config normalizer: strips unwanted WhatsApp/wildcard bindings, sets `butler` ownership defaults, pins `plugins.allow`, configures native Gateway HTTP hooks at `/plugins/webhooks/tetyana-dyck-ci`, and installs `hooks/transforms/tetyana-dyck-ci.mjs` |
| `hooks/tetyana-dyck-ci.mjs` | Native Gateway HTTP hooks transform preserving `POST /plugins/webhooks/tetyana-dyck-ci` (`list_flows`/`ping` → HTTP 204 read-only probe; `create_flow` → JSONL log + `tetyana-dyck` wake) |
| `consolidate_and_rebind.py` | Enforces single OpenClaw installation, rebinds `plugin-skills/{browser-automation,acp-router}` and `bridge/node_modules/openclaw`, syncs `~/.openclaw/tools/whatsapp-ingest/`, and installs durable `wrappers/gateway-preflight-wrapper.sh` |
| `verify_patches.py` | Aggregates all retained/adapted/retired patch checks (`--expected-version 2026.12.4`) |
| `restoration_checklist.py` | Timed pre-upgrade baseline and upgrade/rollback restoration verifier enforcing the 30-minute outage budget (`DEC-001`) |

## Upgrade Sequence (Two-Stage Bridge + Consolidation)

1. Confirm quiet window (`22:00–08:00 America/Chicago`), zero running cron jobs (`~/.openclaw/cron/jobs-state.json` has no `runningAtMs`), and `>= 10 GiB` free disk space.
2. Record `SHUTDOWN_TS` (`T=0`) and stop `ai.openclaw.gateway` (`launchctl bootout gui/$(id -u)/ai.openclaw.gateway`).
3. Create a full APFS copy-on-write (`cp -Rc`) rollback snapshot of `/opt/homebrew/lib/node_modules/openclaw`, `~/.openclaw/{openclaw.json,.env,ngrok-policy.yml,exec-approvals.json,update-check.json,agents,plugins,devices,nodes,telegram,delivery-queue,logs,identity,cron,extensions,npm,flows,tasks,plugin-state,memory,plugin-skills,service-env,tools/whatsapp-ingest,tools/butler-core/bridge,wrappers}`, `workspace*/{.openclaw,memory/.dreams}`, `~/Library/LaunchAgents/ai.openclaw.gateway.plist`, and `~/.local/share/butler-core/runtime.json`.
4. Pre-migration repair (non-destructive, preserving all history): align mismatched `2026.5.27` primary transcript header IDs to filenames, backfill missing top-level `sessionId` fields in `sessions.json` from `systemPromptReport.sessionId`, archive colliding duplicate `.jsonl` forks and orphan `.acp-stream.jsonl` files out of `sessions/`, and remove retired `webhooks` / `phone-control` entries before Stage 1.
5. Bridge stages under standalone NVM Node 24 (`v24.23.0`): run `openclaw@2026.9.5 doctor --fix` followed by `openclaw@2026.9.7 doctor --fix`.
6. Target upgrade: install `openclaw@2026.12.4` (`--allow-scripts=openclaw`) into `/opt/homebrew`, upgrade `@openclaw/{codex,acpx,perplexity-plugin,whatsapp}@2026.12.4`, rebind peer `node_modules/openclaw` symlinks, deploy `butler-core-bridge` `v0.1.1`, pre-apply `apply_config_patches.py --apply`, and run `openclaw@2026.12.4 doctor --fix`.
7. Converge ClawHub metadata & apply reusable patches:
   - `openclaw plugins update whatsapp --accept-capabilities --acknowledge-install-policy-warning` (must run **before** patching WhatsApp so post-boot plugin auto-convergence does not overwrite `extensions/whatsapp`)
   - `apply_config_patches.py --apply` (including `gateway.trustedProxies: ["127.0.0.1", "::1"]` for local loopback `ngrok` ingress to native Gateway HTTP hooks)
   - `consolidate_and_rebind.py --apply --remove-nvm-duplicates`
   - `implementation/whatsapp-ingest/install.py`
   - Update `runtime.json` `node_bin` to NVM Node 24 and commit sanitized config via `version_config.py --commit --check`
   - Confirm `openclaw config validate --json` and `verify_patches.py` pass
   - `openclaw gateway install --force --port 18789 --wrapper ~/.openclaw/wrappers/gateway-preflight-wrapper.sh`
8. Run `restoration_checklist.py --mode upgrade --expected-version 2026.12.4 --shutdown-ts "$SHUTDOWN_TS" --budget-seconds 1800 --run-workers --ngrok-url https://<tunnel-domain>`.
9. If any check fails or the rehearsed rollback deadline is reached with checks still pending, execute immediate rollback (restore `2026.5.27`, Node 22 runtime, previous config/state/plist/symlinks, start gateway, and run `restoration_checklist.py --mode rollback --expected-version 2026.5.27 --shutdown-ts "$SHUTDOWN_TS"`).

## Verification Record (2026-12-07 / 2026-12-08)

### Rehearsal & Timed Rollback (Isolated Copy, Port `19789`)

- **Rehearsed upgrade duration:** `530.39 s` (`8m 50s`) — APFS snapshot `11.17 s`, bridge `2026.9.5` `70.57 s`, bridge `2026.9.7` `97.01 s`, npm installs `28.92 s`, `2026.12.4 doctor --fix` `285.87 s`, reusable patches/VCS `0.70 s`, isolated `2026.12.4` boot + webhook/cron/skills/plugins probes `36.15 s`.
- **Rehearsed rollback to verified `2026.5.27` recovery:** `21.27 s`.
- **Combined rehearsed upgrade + rollback:** `551.66 s` (`9m 12s`) <= `1800 s` (`DEC-001` 30-minute outage cap).
- **Derived rollback deadlines:** hard latest start `T + 1778.73 s` (`29m 38s`), conservative operational trigger `T + 1598.73 s` (`26m 39s`).

### Production Cutover (`2026-12-08 01:11:07` – `01:28:05 America/Chicago`)

- **Outage duration:** **`1015.17 s` (`16.92 min`)** to verified restoration checklist (`1018.0 s` / `16.97 min` including post-checklist skills/plugins/launchd audit) <= `1800 s` budget (`DEC-001`).
- **Stage timings:** shutdown `0.56 s`, complete APFS snapshot `26.81 s`, pre-migration repair `2.96 s` (`2575` headers, `3` `sessionId` backfills, `11` archived duplicates, `1` archived `.acp-stream.jsonl`), bridge `2026.9.5` `210.94 s`, bridge `2026.9.7` `122.99 s` (`rc=0`), `openclaw@2026.12.4` + plugin installs `21.09 s`, `2026.12.4 doctor --fix` `434.87 s` (`pending_deferred=[]`, `blockers=0`), ClawHub `plugins update whatsapp` + reusable patches/VCS/verify `42.27 s`, LaunchAgent install + channel/bridge readiness `126.74 s`, restoration checklist `23.29 s`.
- **Restoration checklist (`32/32` PASS):**
  - Telegram (`butler`, `tetyana-dyck`): running & connected, `lastError=null`
  - WhatsApp (`default`): linked, running, connected, `healthState=healthy`, passive/ghost patch verified intact post-boot
  - Cron dispatch: `sqlite` store (`17/17` enabled jobs, `0` running)
  - `butler-core` bridge: `v0.1.1` connected, fresh heartbeat, `0` alarms
  - Representative worker runs: Codex (`OK_CODEX_SMOKE`, `8.2 s`) & Claude (`OK_CLAUDE_SMOKE`, `8.5 s`)
  - Authenticated webhook via ngrok: `POST /plugins/webhooks/tetyana-dyck-ci -> HTTP 204` (`317 ms`); exposure probe `7/7` PASS
  - Single installation (`which -a openclaw` -> `/opt/homebrew/bin/openclaw`, `OpenClaw 2026.12.4 (ba32dcf)` on Node `v24.23.0`), `plugin-skills` rebound (`browser-automation` eligible, `acp-router` bound), `verify_patches` `23/23` OK, `~/.openclaw/.git` commit `f1d66bbaf6a8` (`8` tracked files, `0` secret leaks).

## Tests

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s implementation/gateway-upgrade/tests -v
node --test implementation/gateway-upgrade/tests/webhook-transform.test.mjs
```
