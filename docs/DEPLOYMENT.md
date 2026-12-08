# Production Deployment and Drift Verification

All production deployments for iButler go through **exactly four** versioned commands in
[implementation/deploy/bin/](../implementation/deploy/bin/), governed by the single
ownership manifest [implementation/deploy/manifest.json](../implementation/deploy/manifest.json).

Every command exports files strictly from a chosen Git commit (`git archive <sha>`), never
from an uncommitted working tree, requires explicit owner authorization for mutating deploys,
backs up overwritten or removed files outside the repository, verifies the installed and
running artifacts before recording success, and provides a strictly read-only drift check.

## The four production deployment commands

| Order | Release | Command | Owns |
| --- | --- | --- | --- |
| 1 | `butler-core` | `implementation/deploy/bin/deploy-butler-core` | Core `.venv` wheel (`BUILD_COMMIT`), `ButlerCore.app` (preserved unless missing or `launcher.swift` changed), `bin/butler-core` wrappers, workspace `butler_core_client.py` & `butler_rules.py`, OpenClaw bridge plugin files, `com.boris.butler-core` LaunchAgent, `runtime.json`, and staged `config-generated.json` (never auto-activated). |
| 2 | `ambient-awareness` | `implementation/deploy/bin/deploy-ambient-awareness` | Ambient `.venv` wheels (`butler_core` + `butler_ambient` built with `BUILD_COMMIT`), 6 native Swift helpers + `libspeexdsp.1.dylib`, `ButlerAwareness.app` (TCC-preserved unless missing or `launcher.swift` changed), `~/Applications/Butler.app` (`ButlerGitCommit`), `bin/butler-ambient` wrappers, `butler-ambient` entry in `mcporter.json`, `com.boris.butler-awareness` & dialogue Ollama LaunchAgents. |
| 3 | `shared-assets` | `implementation/deploy/bin/deploy-shared-assets` | Butler workspace CLIs (`bin/*`), libraries (`lib/*`), `workspace-tetyana-dyck/bin/tetyana-pr`, **both** copies of `news_video.py` (Butler and Bamberg from the same `implementation/news-video/lib/news_video.py`), **both** copies of `news-video-episode-v1.json`, Butler `edition.json`, docs, policies, skills, model catalog, userbot plist, worker prompts, and all **12 Butler OpenClaw cron jobs** (prompt files + stored OpenClaw messages). |
| 4 | `bamberg-edition` | `implementation/deploy/bin/deploy-bamberg-edition` | Bamberg `edition.json`, `AGENTS.md`, `IDENTITY.md`, `SOUL.md`, `USER.md`, `sources.json`, `bin/bamberg-*`, `lib/bamberg_*.py`, `skills/bamberg-news/SKILL.md`, Bamberg worker & cron prompt files, and both **2 Bamberg OpenClaw cron jobs** (`bamberg-news-morning`, `bamberg-news-evening`). |

Ownership is strictly disjoint: every managed production path and every managed OpenClaw
cron job belongs to **exactly one** release in [manifest.json](../implementation/deploy/manifest.json).
Private host configuration, credentials, OAuth tokens, SQLite databases, logs, memory,
runs, and `~/.openclaw/openclaw.json` are explicitly excluded from managed overwrites and
leftover cleanup.

## Common subcommands

All four commands expose the exact same subcommands:

```sh
# Mutating deployment from an exact Git commit (requires owner authorization):
implementation/deploy/bin/deploy-<release> deploy \
  --commit <git-sha-or-ref> \
  --authorize "<owner-approval-reference>" \
  [--json]

# Strictly read-only drift verification (no authorization required):
implementation/deploy/bin/deploy-<release> drift [--compare-ref HEAD] [--json]

# Strictly read-only deployment record inspection (no authorization required):
implementation/deploy/bin/deploy-<release> status [--json]
```

Optional overrides for isolated verification or custom locations: `--repo <path>`,
`--home <path>`, and `--state-dir <path>` (defaults to `~/.local/share/butler-deploy`).
Pass `--prune-leftovers` to `deploy` to back up and remove unmanaged leftovers (such as
legacy `.bak-*` files) from managed directories while preserving all private data.
`deploy-butler-core deploy` also accepts `--install-bridge` for first-time one-off OpenClaw
bridge plugin setup (which restarts the gateway only when explicitly passed).

## Selecting a commit and providing owner authorization

1. Commit and push/review the target changes in Git first; **working tree edits are ignored**
   during deployment because `deploy` always exports via `git archive <commit>`.
2. Capture the exact commit SHA (`git rev-parse HEAD` or a specific commit SHA).
3. Obtain explicit owner approval and pass a non-empty authorization reference via
   `--authorize "<owner-approval>"` (for example, `--authorize "owner-approved-2026-12-08"`).
   Omitting or leaving `--authorize` blank exits non-zero without touching disk or state.

## Required deployment order for multi-release changes

If a change touches only one release, run only that release's command. When a change spans
multiple releases, deploy in this exact order so downstream runtimes and workspaces see the
updated contracts and shared libraries before verifying:

1. **`deploy-butler-core`** — updates the core daemon, bridge, and client/rules contract.
   (If a new policy configuration wave was staged, activate it separately as an explicit owner
   action — see below.)
2. **`deploy-ambient-awareness`** — builds and installs both `butler_core` and
   `butler_ambient` from the commit, updates native helpers, `~/Applications/Butler.app`, and
   the `butler-ambient` MCP entry, and verifies the running daemon commit and UI bundle.
3. **`deploy-shared-assets`** — installs Butler workspace CLIs/libs/docs/prompts, updates
   **both** Butler and Bamberg copies of `news_video.py` and `news-video-episode-v1.json`
   from the single repository source, updates and verifies all 12 Butler OpenClaw cron job
   messages, and kicks `ai.openclaw.tg-userbot` if loaded.
4. **`deploy-bamberg-edition`** — installs Bamberg's `edition.json`, scripts, libraries, and
   prompts, updates and verifies both Bamberg OpenClaw cron job messages, and verifies
   `bamberg_news.load_edition_settings()` against the installed shared renderer.

Example full four-release rollout at commit `$SHA`:

```sh
SHA="$(git rev-parse HEAD)"
AUTH="owner-approved-$(date +%F)"

implementation/deploy/bin/deploy-butler-core deploy --commit "$SHA" --authorize "$AUTH"
implementation/deploy/bin/deploy-ambient-awareness deploy --commit "$SHA" --authorize "$AUTH"
implementation/deploy/bin/deploy-shared-assets deploy --commit "$SHA" --authorize "$AUTH"
implementation/deploy/bin/deploy-bamberg-edition deploy --commit "$SHA" --authorize "$AUTH"
```

## Policy configuration activation (separate owner action)

`deploy-butler-core` **never** auto-activates policy configuration changes on an existing
`butler-core` state database. It preserves owner overrides (`backburner`, `retention`), stages
the regenerated candidate at `~/.local/share/butler-core/config-generated.json`, and
verifies that the daemon's active `ConfigVersion` did not change during deployment.

When the owner explicitly wants to review and activate the staged policy configuration:

```sh
~/.openclaw/tools/butler-core/bin/butler-core config diff \
  ~/.local/share/butler-core/config-generated.json
~/.openclaw/tools/butler-core/bin/butler-core admin activate \
  ~/.local/share/butler-core/config-generated.json \
  --state ~/.local/share/butler-core
```

## Checking status and read-only drift

Deployment records are stored at `~/.local/share/butler-deploy/releases/<release>.json`.
Backups taken prior to overwrites or removals are stored in timestamped directories under
`~/.local/share/butler-deploy/backups/<release>-<YYYYMMDDTHHMMSSZ>-<shortsha>/`.

Run read-only status and drift checks across all four releases at any time:

```sh
for rel in butler-core ambient-awareness shared-assets bamberg-edition; do
  implementation/deploy/bin/deploy-"$rel" drift --compare-ref HEAD --json
done
```

### Interpreting `drift` output

- **`status: "clean"`, exit `0`**: the live installation is `verified` and every managed
  file, renderer copy, OpenClaw cron job message, and running daemon/app matches
  `recorded_commit`.
- **Local drift vs. newer repository revision**:
  - `has_local_drift: false` with `repo_comparison.newer_than_recorded: true` means the live
    host is **clean** at `recorded_commit`, while `HEAD` (or `--compare-ref`) has newer
    repository changes (`repo_comparison.changed_in_repo`) not yet deployed.
  - `has_local_drift: true` (exit `2`) means the live host itself differs from
    `recorded_commit`, or the last deployment is incomplete/uninstalled.
- **`changed`**: managed files whose on-disk SHA-256 or executable mode differs from the
  rendered file at `recorded_commit`.
- **`missing`**: managed files from `recorded_commit` that are absent on disk.
- **`leftover`**: obsolete previously tracked assets still on disk, or unmanaged
  code/prompt/backup leftovers (`*.bak*`, `*.pre-*`, stray scripts/modules) inside a
  release's managed directories. Private host data and files owned by the other three
  releases are never flagged as leftovers.
- **`renderer_copies`** (`shared-assets`): evaluates `~/.openclaw/workspace-butler/lib/news_video.py`
  and `~/.openclaw/workspace-bamberg-news/lib/news_video.py` **independently** against
  `implementation/news-video/lib/news_video.py` at `recorded_commit` and checks whether both
  live copies are identical.
- **`cron_drift`** (`shared-assets`, `bamberg-edition`): read-only inspection via OpenClaw
  reporting any missing managed cron jobs or stored message mismatches against the rendered
  prompts at `recorded_commit`.
- **`runtime_drift`** (`butler-core`, `ambient-awareness`): read-only checks of running
  daemon version/commit (`core.sock` / `ambient.sock`), installed venv `_release.json`, and
  (for Ambient) `~/Applications/Butler.app` `Info.plist` commit and binary SHA-256.

## Identifying and recovering from an incomplete or interrupted deployment

Before modifying any live file, every `deploy` command writes `status: "in_progress"` and
`verified: false` to `~/.local/share/butler-deploy/releases/<release>.json` while preserving
`previous_verified_commit` and `previous_verified_assets`.

If any step fails or is interrupted (copy error, missing OpenClaw cron job, stored message
mismatch, daemon failing to start on the target commit, `SIGINT`/`SIGTERM`, or verification
error), the command exits non-zero and atomically records:

- `status: "incomplete"`
- `verified: false`
- `failed_stage` (`install`, `activate`, or `verify`) and `error`
- `backup_dir` containing pre-deploy copies of modified targets

Both `status` and `drift` immediately report `deployment_incomplete: true` (exit `2`).

### Safe recovery procedure

1. Inspect the failure cause with `deploy-<release> status --json` (and `drift --json`).
2. Fix the underlying cause (for example, recreate a missing OpenClaw cron job, resolve a
   daemon startup issue, or choose the last known-good `previous_verified_commit`).
3. Re-run the owning deployment command with either the target commit (to complete the
   rollout) or `previous_verified_commit` (to roll back cleanly):

   ```sh
   implementation/deploy/bin/deploy-<release> deploy \
     --commit <target-or-previous-verified-sha> \
     --authorize "<owner-approval-reference>"
   ```

4. Re-running `deploy` preserves all local private configuration, OAuth credentials,
   YouTube destinations, SQLite state, and logs, removes obsolete assets from the previous
   baseline, re-verifies every file/cron/runtime check, and only marks `status: "verified"`
   once all checks pass. Pre-deploy file backups remain intact under
   `~/.local/share/butler-deploy/backups/`.
