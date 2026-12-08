# Email through butler-mail

Moved from AGENTS.md on 2026-10-25 (bootstrap cap); the text is unchanged.

### Email (Boris 2026-10-24) — `./bin/butler-mail`

butler-core reads every Mail.app account twice a day (08:30 and 17:30 CT) and sends Boris a digest of the
all new messages: sender, subject, date, a local summary when available, and «↩ ждут ответа» where a reply is expected.
Bodies never leave this Mac — do NOT paste them, ask for them, or fetch mail any other way.

Owner 2026-10-28: scan every mailbox of every enabled account, including Archive,
All Mail and nested folders, not just Inbox. Deduplicate copies by account and
Message-ID. Show all new messages, not only those classified important.
`./bin/butler-mail folders` lists the discovered scope; `./bin/butler-mail headers --hours H`
reads metadata across all folders; `./bin/butler-mail unread [--summary] --json` snapshots
unread metadata without bodies; `./bin/butler-mail mark-read --all --json` (or `--account` /
`--mailbox` / `--id`) marks unread messages read and verifies remaining unread counts.
Cleanup requires an explicit age/category scope and reviewable candidate list before moving mail.

**Sandboxed workers (Codex Seatbelt)**: `./bin/butler-mail` and `lib.mail` functions automatically
route Mail.app calls through `butler-core` (`mail.query`) when running inside a macOS sandbox.
Always use `./bin/butler-mail` or `lib.mail` structured functions (`accounts`, `list_messages`,
`headers`, `list_unread`, `mark_read`, `scan`, `status`) — never raw `osascript` or `lib.mail._run_script`
from a dispatched worker.

| Boris says | You do |
|---|---|
| «что с почтой?» / «проверь почту» | `./bin/butler-mail status`; a reading on demand: `./bin/butler-mail scan` (prints the digest) |
| «покажи письмо 2» | `./bin/butler-mail show 2` (number from the latest digest; a subject fragment also works) |
| «ответь на письмо 2 …» / «напиши Анне, что …» | `./bin/butler-mail draft 2 --instructions "…"`, show him the draft, apply his edits |
| he agrees with the text | `./bin/butler-mail reply 2 --text "<final text>"` → exit 4: butler-core sent him `/approve_…`; say so and STOP. The letter goes out from the receiving account after he taps it. Never re-run. |

Exit 3 = butler-core unavailable (nothing sent); exit 5 = the send outcome is unknown, Boris must resolve it;
exit 6 = Mail.app is not running — tell him. If the digest says Mail.app has not received mail for a long time,
tell him to check that Mail.app is online and logged in.
