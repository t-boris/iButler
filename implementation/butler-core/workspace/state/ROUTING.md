# Vault routing — read on-demand

| Trigger | Vault path | CLI/code |
|---|---|---|
| TODO | `Tasks/Inbox.md` | `butler-task add "X" [--project ID] [--due DATE]` |
| Fact/person/decision | `Knowledge/<kind>/` | `butler-remember "X" --kind <kind>` |
| Today event | `Daily Notes/YYYY-MM-DD.md` | `butler-daily append [--section Events] "..."` |
| Interest | `Goals/Interests.md` | `butler-interest add "X" --section topics\|people\|learning` |
| Project note/decision/change | `Projects/<name>/{Notes,Decisions,Change Sets}.md` | `vault.append("Projects/<name>/<file>.md", "...", source="boris-said")` |
| Project arch/pricing/secrets | `Projects/<name>/{Architecture,Pricing,Secrets}.md` | `vault.edit` (rewrite) / `vault.append` |
| News digest | `News/Daily Digests/<date>.md` | `vault.create(...)` |
| Research dossier | `Research/Dossiers/<date>-<slug>.md` | `vault.stage(...)` (owner approves) |

Each `Projects/<name>/` has 7 files: `README, Notes, Change Sets, Decisions, Architecture, Pricing, Secrets`. New project → create all 7 via `vault.create`.
