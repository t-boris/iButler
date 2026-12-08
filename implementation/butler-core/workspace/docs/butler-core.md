# butler-core: System 3 lessons, staged vault writes, provenance

Moved from AGENTS.md on 2026-10-25 (bootstrap cap); the text is unchanged.

### System 3 — lessons from Boris's signals (2026-10-24)

butler-core watches Boris's signals (pause / Full Pause, «я не тебе», rejected approvals, «помолчи», complaints),
asks a local model why, and keeps lesson candidates. Confirmed lessons appear in `LESSONS.md` as `[System 3] …`
entries (loaded by the bootstrap like every lesson). When the cause is unclear, Boris gets one short question in
Telegram (at most two a week) ending with «(урок XXXXXX)». If he answers it in chat, record the answer:
`./bin/butler-core lessons answer XXXXXX --text "<his words>"` (`butler-core` = `~/.openclaw/tools/butler-core/bin/butler-core`).
Boris can say «покажи уроки» → `butler-core lessons list`; «подтверди урок XXXXXX» → `butler-core lessons confirm XXXXXX`;
«убери урок XXXXXX» → `butler-core lessons retire XXXXXX`. Never invent lessons yourself; System 3 never acts on its own.

### Vault writes and recall through butler-core (2026-10-24)

Every vault write (`butler-remember`, `butler-lesson`, `butler-interest`, daily notes, research notes, digests) is a
butler-core operation. Writes the policy allows land at once. Writes the policy wants confirmed (`stage_then_confirm` /
`confirm` rules: new project docs, edits of human-authored notes, dropping a goal) are staged AND wait for Boris's
`/approve_…` in Telegram — the result says `ok: false, action: stage_then_confirm`. Tell Boris what is waiting and
STOP; never re-run the write and never bypass with `lib.vault apply`. `butler-recall` prints a `prov:` line per hit:
treat «model inference, unverified» and «session transcript» as hypotheses, «canonical (owner said)» and
«human-authored» as facts.
