# OpenClaw Multi-Agent Pipeline — Setup Plan

---
## PLAN — News-video says the wrong weekday (2026-12-12, APPROVED)

Owner, 2026-12-12: «Доброе утро, сегодня четверг, 12 декабря. Какой четверг? Сегодня суббота» (Butler News).

Evidence:
- `runs/news-video/daily-2026-12-12-morning` (public on YouTube `Z2L0auF_eVI`, 05:46): intro «Сегодня четверг,
  двенадцатое декабря», outro «На этом всё на утро четверга, двенадцатого декабря». 2026-12-12 is a Saturday
  (2024-12-12 was a Thursday — the model's calendar memory).
- Cause: the worker (claude-sonnet-5) receives only `AS_OF=2026-12-12T05:00:00-06:00` and writes the weekday from
  memory. Nothing deterministic checks it: `validate_episode` only checks that `as_of` is ISO-8601.
- Audit of every kept episode in both workspaces (prototype checker, scratchpad `weekday_audit.py`): 532
  «weekday + date» pairs, 5 distinct wrong ones, no false positives:
  - Butler 2026-11-26 morning, outro «утро среды, двадцать шестого ноября» (Thursday)
  - Butler 2026-12-12 morning, intro + outro (Saturday)
  - Bamberg 2026-12-03 morning «Во вторник, второго декабря, Россия выпустила по Киеву…» (Wednesday) — a factual slip
  - Bamberg 2026-12-07 morning «до дедлайна в субботу, шестого декабря» (Sunday)
  - Bamberg 2026-11-18 evening draft, weather «В четверг, 20 ноября» (Friday; draft only)
  - (found by the final checker, which also reads cards) Butler 2026-12-11 morning card «Дедлайн финансирования —
    полночь пятницы, 12 декабря» (Saturday)
- Since PR #18 both workspaces run the same `implementation/news-video/lib/news_video.py`, and Bamberg's
  `validate_episode_file` calls `news_video.validate_episode` → one check covers both channels.

- [x] 1. Validator: in `validate_episode`, for Russian episodes, every «<weekday>[,] <day> <month>» in the scene
      texts (digits or ordinal words incl. «двадцать шестого»; any case form) must match the calendar (year = nearest
      to `as_of`), and «сегодня <weekday>» must equal the `as_of` weekday in its own timezone. Mismatch =
      ValidationError naming the correct weekday («scene intro: «четверг, двенадцатое декабря» — 2026-12-12 is
      суббота»). A weekday without a date («в среду ФРС…») is not checked.
- [x] 2. Tests: today's real phrases fail, corrected ones pass; case forms; digits; «двадцать шестого»; year
      boundary («в субботу, 2 января» from a December episode); «сегодня пятница» without a date; weekday without a
      date passes. Mutation check. Regression: the checker over all kept episodes flags exactly the 5 known slips.
- [x] 3. Prompts (content rules go to worker prompt + SKILL.md, lessons 2026-07-19): one rule in the Butler worker
      prompt, `skills/news-video/SKILL.md`, the Bamberg worker prompt and Bamberg skill — «never write a weekday from
      memory; compute it (`date -j -f %F <date> +%A`); the validator rejects a mismatch».
- [ ] 4. Branch + PR; deploy with `deploy-shared-assets` and `deploy-bamberg-edition` from the merged commit.
      Caveat: shared-assets shows live drift in two runtime files (`config/model-catalog.json` — live has
      `gpt-6.3-astra` + fresh fetch stamps; `state/research-categories.json` — live counts are higher). A deploy
      overwrites them with the repo copies (backed up).
- [ ] 5. Verify: `validate` on today's real episode fails with the expected message; a corrected copy passes; the
      2026-12-11 episodes pass; after the next scheduled runs, read their intro/outro.

---
## PLAN — News-video narration: Milena instead of the real voice, «точка» read aloud (2026-12-03, APPROVED)

Owner, 2026-12-03: «Не работает озвучка butler news — используется default голос, он ужасен и читает точки. Чини как
было раньше… то же самое насчёт Bamberg news». Answers 2026-12-03: whole plan approved (incl. the edge-tts upgrade);
Bamberg voice = edge Dmitry as before (prompt + cron follow AGENTS.md); a degraded voice = publish + Telegram notice.

Evidence (run.json of every kept run, dispatch logs, whisper transcript of the published MP4s):
- **Butler**: cedar (OpenAI) on every run through 12-02. 12-03 morning + evening are `macos Milena`. Chain: the Claude
  worker renders in a foreground Bash call; the render takes ~20 min, the Bash tool caps at 10 min and backgrounds it,
  the worker's session ends, the render dies (14 of 22 cedar clips already paid). Butler's recovery dispatches then
  chose a "free" voice (renderer does not reuse already-synthesized audio, so re-running cedar would pay twice):
  `--tts edge` (broken, see below) → `--tts macos` → Milena. Evening copied «the same proven method» (`--tts macos`).
- **Bamberg**: `--tts edge` on every run (its AGENTS.md says «edge only, never OpenAI TTS»; its worker prompt and cron
  say «MUST pass --tts openai» — the agent notices the conflict and follows AGENTS.md; unchanged since 2026-08-01).
  edge-tts 7.2.8 gets HTTP 403 from Microsoft on every call since at least 2026-11-19 (older runs pruned) → the
  renderer silently falls back to Milena per scene; the warning sits in run.json, nobody is told.
- **«Точка»**: narration like `…минимума[pause:0.3]. Также…` — `_narration_script` splits at the marker and leaves a
  lone "." fragment; `say` reads it as «точка» (transcript: «…минимума. Точка. Также…», «кодекса. Точка. Точка.
  Точка.»). edge returns *no audio* for a lone "." → that scene would fall to Milena too. OpenAI path is immune (it
  strips markers from the whole text) — which is why it never showed while cedar was in use.
- edge-tts 7.4.2 (isolated install in the scratchpad) passes the handshake: Dmitry and Svetlana synthesize; one call
  hit a transient «connection closed before audio» → needs a retry.

- [x] 1. Parser: `_narration_script` drops fragments with no letter/digit and strips punctuation left at the start of
      a chunk after a marker. Tests: `[pause]. ` / `[breath], ` / `[pause]…` produce no punctuation-only part; text
      and pauses otherwise unchanged; mutation check (test fails on the old parser).
- [x] 2. `_tts_edge`: retry a failed fragment (3 attempts, short backoff) before raising. Test with a fake module.
- [x] 3. Upgrade edge-tts 7.2.8 → 7.4.2 in `/opt/miniconda3` (library version bump — needs approval). Live check:
      synthesize a real narration with Dmitry.
- [x] 4. Resume without paying twice: a scene's audio is reused when a sidecar records the same narration hash,
      provider, voice, rate and tempo; written only after a successful synthesis. Re-running the same render command
      into the same run dir then finishes with the same voice. Tests: reuse on match, re-synthesis on any mismatch.
- [x] 5. Render survives the worker's 10-minute Bash limit: `butler-news-video render … --detach` (detached session,
      log + pid next to the run dir) and `butler-news-video wait <run-dir> --timeout 540` (0 = done, 3 = still running,
      1 = failed with log tail). Worker prompt, skill, docs/news-video.md: detach + repeat `wait`; recovery = the SAME
      command (same `--tts`) into the SAME run dir, never a cheaper voice.
- [x] 6. Voice degradation is visible (owner's choice, see questions): record `voice_degraded` + scenes in run.json and
      either refuse publication or publish with a Telegram notice.
- [x] 7. Bamberg: resolve AGENTS.md vs worker prompt to the owner's chosen voice; port items 1–2 (+4/6 if chosen) to
      the Bamberg renderer copy (it is the 2026-10-24 version; patch only the voice functions, no wider sync).
- [x] 8. Deploy to `~/.openclaw/workspace-butler` and `workspace-bamberg-news`; full test suites; one real render of a
      short episode per bot with the new voice path; transcript check for «точка».
- [x] 9. Memory + `tasks/lessons.md`.

Not changed: OpenAI cedar for Butler (standing authorization 2026-07-19), schedules, publish/YouTube flow, the
uncommitted work already in this branch (`authorize_narration_export`, BUG-014 audio filters) — kept as is.

### Review (2026-12-03)

Done and deployed (backups: `workspace-butler/backups/news-video-voice-fix-2026-12-03/`,
`workspace-bamberg-news/backups/*.pre-voice-fix-2026-12-03`, `~/.openclaw/cron/jobs.json.pre-bamberg-voice-2026-12-03`):
- Parser: punctuation-only fragments never reach a voice. edge retry (3 attempts) + render-wide `voice_health`: a voice
  that failed a whole scene gets one attempt in later scenes until it works again (added after a live render lost 5/10
  scenes to a minutes-long edge outage and took 9.6 min; edge-tts 7.4.2 already retries internally).
- Fallback chain per scene (openai → edge only if export allowed → macOS Milena; never silent): `run.json`
  `voice_fallbacks` + `scene_count`; the renderer sends ONE Telegram notice through `butler-notify`
  (`render/voice-notice.json`), for Butler and Bamberg alike (neither schedule sends the video to Telegram).
- `render --detach` + `wait` (0/9/5/4); `render_status` also reads bare pids that agents wrote themselves (found on the
  live 12-03 recovery runs: `wait` crashed on them) and rejects a reused pid.
- edge-tts 7.2.8 → 7.4.2 in /opt/miniconda3 (no other package changed).
- Butler: worker prompt rule 13, SKILL step 9, docs/news-video.md («Voice and interrupted renders»), both cron payloads.
  Bamberg: `bin/bamberg-news` default `--tts edge`, worker prompt + both cron payloads now say edge Dmitry (= AGENTS.md).
  Repo copies of prompts/skill/cron texts re-synced from live (they were months stale); README updated.

Verification:
- Tests: news-video 84 OK; bamberg-news 19 OK; portable `test_voice.py` (21) OK against the live Bamberg copy.
- Real Butler render (deployed CLI, `--tts openai --detach`, then `wait`) of today's evening intro + Waukegan + outro:
  cedar, no fallback, $0.06; whisper: «…до двухлетнего минимума. Также…» — no «точка».
- Real Bamberg render of today's evening episode #1 (deployed CLI, default voice): edge outage, 5/10 scenes Milena,
  notice sent (to Boris's Telegram — a test render; told him). #2 (live code, notifier redirected): 10/10 Dmitry,
  3.1 min, 553 words, no «точка».
- `wait` on the real 12-03 recovery runs: `rendered` (Milena) — the reported problem, now visible.

Open / not done:
- Bamberg still renders in the foreground (no `--detach`): a long edge outage can still approach the 10-minute cap.
- Butler's backup voice is Milena because the core export policy forbids narration to Microsoft (owner's choice).
- Today's two Butler episodes and Bamberg's stay as published (Milena); re-render only on the owner's word.

---
## PLAN — Microphone speech is never a command (2026-11-02, owner decision)

Owner, 2026-11-02: «Butler должен слушать всё, что я говорю, но никогда не воспринимать это как команду, пока я ему не
сказал (или не нажал кнопку)»; «мы не поддерживаем разговор»; «без команды через дисплей (send и т.п.) Butler не выполняет
команды вообще; если сказал — может запускать всё». Evidence: the three MarkView agent starts of 2026-10-28/29 followed a
panel chat message («почини это немедленно») and two card reply buttons Butler itself had offered («Исправить…»,
«Подготовить исправление…»); no case came through overheard speech, but the private voice route sends any verified-owner
utterance to the agent brain without the name (`listening.py`, `general` only requires `explicit_address`).

- [x] 1. Ambient `listening.py`: after an utterance is heard, checked and archived (`retain_transcript`), stop — no voice
      navigation, no local summary request, no voice correction, no routing to the dialogue brain (private or general).
      Mark `heard-only`. Kept: spoken busy/free cues (attention state only), the fixed «я вас слышу» status, dictation
      (starts by button), the panel chat. Policy key `voice_commands` (store, default off); tests that exercise routing
      set it on explicitly. Version bump (patch), CHANGELOG, VERIFICATION.
- [x] 2. Tests: new checks in `tests/test_listening.py` (verified owner utterance → heard-only, nothing queued; name
      does not change that; busy cue still applies; dictation still receives text); adjust the ~11 routing assertions in
      test_general_dialogue / test_capture_pipeline / test_recordings / test_attention. `make test` green before and after.
- [x] 3. Butler rules (`~/.openclaw/workspace-butler`: AGENTS.md = CLAUDE.md, ≤12 000 chars; `docs/markview.md`,
      `docs/ambient-and-display.md`): commands come only from the panel chat (send, dictation), card reply buttons and
      Telegram; what the microphone hears is observation, never an instruction. Starting an agent in MarkView, sending it
      a prompt, `butler-dispatch start code` — only when Boris's own message names that action; «почини/разберись/
      подготовь исправление» → investigate, show the plan on a card, offer a button whose label names the launch.
- [x] 4. Record (BUG-015): MarkView bug in this project (cause, resolution, what stays), link to the archived attention feature.
- [x] 5. Build and install ambient (0.12.3 installed 2026-11-02, service restarted, status OK) (`make build`, wheel into the private runtime as the 0.12.x releases, backup under
      `release-backups/`, service restart — the panel restarts too); verify installed version and the `heard-only` mark
      with the installed package's tests. Live speech check is Boris's.
- [x] 6. Memory + `tasks/lessons.md`.

Not changed: recording, transcription and archive; Telegram; the Display; the dialogue Ollama service stays installed, idle.

Review (2026-11-02): all six items done; 981 tests OK; installed 0.12.3; BUG-015 filed and set to fixed; a live spoken check («heard-only» in the feed) remains with Boris.

---
## PLAN — Butler modular core and reliable tasks (2026-10-24, goal run)

Spec: `docs/features/butler-modular-core-and-reliable-tasks`. Plan: `~/.claude/plans/wiggly-dreaming-stream.md`.
Owner answers recorded as DEC-039, DEC-044–047, DEC-050–057. Git waived (DEC-039). SemVer per package (DEC-044).
One gateway restart approved (DEC-045); ask before any other (DEC-054). No test messages on the owner's behalf.

- [x] Read the whole feature folder; inventory all scenarios (17) of four agents; verify platform hooks
- [x] Record owner answers as decisions before dependent work; discussion entry; I-1/2/3/7 in progress
- [x] W0 core: contracts, store, events, tasks, operations, policy, approvals, routing, delivery,
      config, diagnostics, backup, adapters base, socket API, CLI, daemon, boundary test, ConfigVersion v1
      (97 Python tests; deployed 0.1.0 as com.boris.butler-core, config v1 active)
- [x] W0 backup on Storage0 (sparse bundle, no secrets, 8 generations, 12 h alarm); first generation
      24,760 files / 3.5 GB / 140 s, sample verify 0 bad. Timed full restore drill → W10
- [x] W1 bridge plugin (before_dispatch admission + 👌, delivery records, interrupted turns) + debounce 500 ms
      + read-only cron reconciler; one gateway restart (08:44 CT, pid 13759→88531); 9 node tests + wiring test
- [ ] W1 live evidence: first real owner message admitted with 👌 (metadata only, wait for owner traffic)
- [x] W2 dispatch + ambient voice tasks as tracked operations with reconciliation (butler-core 0.2.0,
      ConfigVersion 2 activated offline per DEC-060; 14 compatibility tests against the installed dispatcher;
      `butler-dispatch status/list` now report `interrupted` instead of running forever)
- [ ] W2 live evidence: first real Butler dispatch recorded by the core (wait for Butler traffic, metadata only)
- [ ] W2 voice switch on together with ambient 0.2.0 (W8 deploy; launcher + core path already in source, 11 tests)
- [x] W3 delivery path (butler-core 0.3.0, ConfigVersion 3, `delivery` switch on): `notify` RPC/CLI/client,
      `butler-notify` and `butler-send-tasks` on the core path (no legacy fallback while switched, DEC-061),
      file deliveries via the Bot API with the account token resolved at send time (DEC-063), ambient
      advice/daily through a switched transport (ships with ambient 0.2.0), the 36 stuck gateway entries
      imported read-only (30 uncertain, 6 failed); 125 core tests, 424 ambient tests
- [ ] W3 live evidence: first real `butler-notify` from a cron dispatch recorded in `butler-core deliveries`
      (metadata only; no test message is sent on the owner's behalf)
- [x] W4 Todoist idempotent operations (butler-core 0.4.0, ConfigVersion 4, `todoist` switch on): Sync commands
      with operation-derived uuids, reconcile by task state/content/absence, delete and bulk import approval-gated;
      installed `lib/tasksync.py` on the core path (13 tests incl. the installed-library harness; 138 core total)
- [ ] W4 live evidence: first real `butler-task add` recorded as `todoist.create` (metadata only)
- [x] W5 YouTube publish operation (news-video, lecture, Bamberg), TTS/whisper export operations
      (butler-core 0.5.0, ConfigVersion 5, `youtube` + `exports` on; DEC-064; 20 tests incl. installed CLI and
      news_video harnesses; `butler-youtube status`/`find` probed read-only against the real channel)
- [ ] W5 live evidence: next daily news upload recorded as `youtube.publish_news`; next `transcribe-via-openai` as
      `export.voice-note`; next render as `export.narration.openai` (metadata only)
  - 2026-10-26: Bamberg uploads recorded as `youtube.publish_news` (3 succeeded). Butler's did NOT: `butler-daily`
    was not in the CLI's standing check, so four runs (10-25 ×2, 10-26 ×2) became `youtube.publish` awaiting Boris
    (exit 4 → «(agent) failed»). Fixed in installed `bin/butler-youtube` (`STANDING_PROFILES`, backup in
    `backups/butler-youtube.2026-10-26-pre-standing-profiles`) + regression tests in `test_youtube_cli.py`.
    Evening 10-26 recovered the same day (Boris: "Re-route via standing path"): stale op-308f3c70 cancelled, upload
    key is now `youtube:<kind>:<sha256>`, published as `youtube.publish_news` op-3cc6745b → youtu.be/ecv3OQaS0Qs
    (Butler AI News, receipt written, repeat run returns it without re-upload). 14 tests in test_youtube_cli +
    test_media pass.
    Still open: first scheduled Butler run after the fix (2026-10-27 05:00 CT) must show `youtube.publish_news`;
    stale approvals for 10-25 morning/evening and 10-26 morning (21fbb1, 40dc38, c1ea89) are Boris's to approve or
    cancel; 10-24 evening has no operation at all
- [x] W5e Email digest and approved replies — feature `butler-email-digest-and-approved-replies` (REQ-001…005,
      DEC-001 mechanism): butler-core 0.6.0, ConfigVersion 6, `mail` switch on; lib/mail.py + bin/butler-mail;
      13 tests (core + library harness); AGENTS.md/CLAUDE.md email section
- [ ] Email live evidence: first scheduled reading at 17:30 CT delivered as a `digest`; first approved reply
      recorded as `mail.reply` (metadata only)
- [ ] Conversational skill, first iteration — feature `butler-conversational-skill-addressee-dialogue-state-and-turn`
      (REQ-029…035, DEC-001 of that feature; ambient 0.3.0; before W6)
  - [x] A. Session state (conversation.Session: partner, pending question/expected answer, last_at, silence
        {scope, until, resume}); answer to Butler's question within 60 s accepted without the name; «помолчи» = 10 min
        default, stated duration or «пока на звонке»; name resumes; visible in panel + diagnostics
  - [x] B. Vision cues from YuNet landmarks (sensing.Verifier._faces → geometry; Evidence.scene: owner_facing,
        owner_talking, others_present, faces); feed aggregates per utterance; addressee prompt data + rule:
        no name + others present + owner turned away → silent; no image → audio path, diagnostics say so
  - [x] C. Two-stage turn end: 0.45 s pause → fast local ASR → unfinished text → wait ≤1.5 s for continuation
  - [x] D. Interruptions: backchannel list never stops playback; stop latency recorded; history keeps the spoken
        prefix; correction during preparation supersedes (reason recorded)
  - [x] E. Three judgements + five outcomes per turn (silent/repeat/wait/revise/answer) in diagnostics and the panel feed
  - [x] F. Private-content re-check right before playback; withheld + short notice when someone appeared
  - [x] G. Metrics in diagnostics (outcomes, interventions, corrections, stop latency p50/p95, vision used,
        backchannels); 13 scene tests + 11 state tests; verify.py PASS (21); ambient 0.3.0 deployed 2026-10-24
  - [x] ASR phantoms (owner report «спасибо / продолжение следует»): Silero VAD in whisper.cpp, no temperature
        fallback, -sns/-nth/-lpt, phantom filter with speech-energy check (DEC-002 of the feature)
  - [ ] Live evidence: outcomes/metrics after real owner sessions (metadata only); «готово»-after-completion
        prompt rule and the labelled calibration set (REQ-033 AC2) remain open
- [x] W6 knowledge + vault (butler-core 0.7.0, ConfigVersion 7, `vault` + `knowledge` on): search boundary on
      operation rules (`sources`), `vault.write`/`vault.write_confirmed` applying the installed library's specs with
      checksum-bound approvals and `core-check` reconciliation, `knowledge.recall` recorded before any search,
      provenance labels on every recall hit; 10 tests (core + installed-library harnesses); 176 core tests
- [x] W4 live evidence: two real `todoist.create` operations succeeded through the core (2026-10-24)
- [ ] W6 live evidence: first real `vault.write` from a cron digest / `butler-remember` (metadata only)
- [x] W7 ingest events (userbot, WhatsApp) in ingest store (butler-core 0.8.0, ConfigVersion 8, `ingest` on):
      lib/inbox.py admits every buffered message as a raw_local_only event under its stable key, metadata only,
      with catch-up after a core outage and `message.processed` events; userbot restarted to load it; 3 harness tests
- [ ] W7 live evidence: first real ingest events from the userbot/WhatsApp (counts only)
- [x] W8 ambient observation events ≤60 s (ambient 0.3.1 + butler-core 0.9.0, ConfigVersion 9: `observation` and
      `voice_tasks` on): core_link outbox → events.admit (span/counts/kinds only) and feedback.record (full_pause,
      resume, consent_revoked, silence_request); 5 tests; 459 ambient tests; verify.py 21 PASS; service restarted
- [ ] W8 live evidence: first real ambient observation event and voice job through the core (counts only)
- [x] W9 tetyana-dyck PR/merge/deploy operations (butler-core 0.10.0, ConfigVersion 10, `github` on): `tetyana-pr open`
      = push + PR + squash auto-merge as one `github.pr` operation keyed by branch+commit, settled from GitHub; deploy
      stays CI-only (no local action); AGENTS.md steps 10–13 point at the wrapper; 7 tests incl. the real wrapper with
      git and gh faked; 186 core tests
- [ ] W9 live evidence: Tatyana's next feature PR recorded as `github.pr` (metadata only)
- [x] W10 System 1 shadow, failure matrix, latency/load profile, disk-loss drill, versions, release, deploy
  - [x] System 1 shadow deployed (butler-core 0.11.0): s1-llm-auto-router ONNX installed, 4.5 ms/prediction in tests, doctor shows it available; live samples arrive with the first admitted owner chat message
  - [x] Disk-loss drill: `admin restore` of gen-20261024T133928Z — 24,760 files, 25.4 s, 0 corrupt, accounting restored
  - [x] verify.py (all suites → evidence/results.json) written; VERIFICATION.md pending the run
  - [x] lessons-weekly-decay repaired: delivery channel set (telegram/butler, best-effort), `butler-lesson --help` exits 0
  - [x] VERIFICATION.md with the failure matrix, load profile and live latency; CHANGELOG 0.12.0
- [x] W0+ feedback events captured by the core from the start (REQ-027, DEC-058)
- [x] W11 System 3 (butler-core 0.12.0, ConfigVersion 11, `system3` on; ambient 0.3.2 reports corrections): local
      cause analysis of feedback events into lesson candidates (merged by persona/cause/signal), owner questions ≤2/week,
      confirmed lessons exported to LESSONS.md via butler-lesson (retire removes them), daily compliance check with
      alarm + notice at 3 violations, `butler-core lessons …`; 7 tests; 197 core tests; lessons-weekly-decay repaired
      behaviour lessons in the existing butler-lesson store, compliance check, bounded feedback questions,
      repair lessons-weekly-decay
- [ ] Spec statuses per wave; VERIFICATION.md; final checklist

---
## PLAN — Butler ambient: owner answers Q-013–Q-016 (2026-10-24, goal run)

Spec: `docs/features/butler-vision-and-ambient-awareness`. Answers recorded as DEC-062–066,
new requirements REQ-026 (general conversation) and REQ-027 (event key frames).
GitHub/Git items waived by DEC-005 (no repository). Own runtime refresh authorized by DEC-064.

- [x] Baseline verify.py green before changes (21 jobs, 440 tests)
- [x] Record answers: DEC-062 (Q-013), DEC-063 (Q-014), DEC-064 (deploy), DEC-065 (Q-015), DEC-066 (Q-016)
- [x] Mark Q-013–Q-016 answered; discussion entry; REQ-026, REQ-027
- [x] I-27 / REQ-026: general (unverified) conversation route — listener, conversation worker,
      identity-independent cancellation, fixed owner-required replies, diagnostics; 20 tests
      (3 against the real local Qwen3.5:9b dialogue model; prompt fixed for unnamed follow-ups
      and visual intents after those real-model tests failed)
- [x] I-28 / REQ-027: automatic important-event camera key frames — detection, spacing, daily cap,
      provenance, owner deletion, Pause; 16 tests
- [x] I-29 / DEC-066: background vision model qwen3.5:9b in own installed config (validated path)
      — no code change needed (thinking disabled, shared-model preemption exists); applied with
      ui-settings-update (validated local + vision); doctor: both roles qwen3.5:9b ready;
      10-min throughput probes before/after the switch
- [x] Update plan.md tasks, overview, requirement statuses as work lands (I-28/I-29 verified, I-27
      in_progress; REQ-027 verified, REQ-026 in_progress, REQ-025 criteria restored; discussion entry)
- [x] verify.py full run green (tests + native builds + wheel) — final run 21/21 jobs, 420 feature
      tests, source hashes match (results.json 2026-10-24T06:45Z)
- [x] Deploy own runtime (refresh-streaming.py: backup, own LaunchAgent only, config/agreements/preferences
      unchanged; own UI restarted); live metadata probe (counters only)
- [x] Independent code review of the privacy boundary: 1 critical + 4 major + 3 minor found, all fixed
      (explicit general-turn token ownership, end_general, locked identity-loss cancel, no private
      preemption, fixed confirmation reply, frame fsync + startup reconciliation, activity vs previous
      observation, corrections); re-review confirmed; 3 residual minors also fixed with mutation-checked tests
- [x] Final review section + checklist

### Review (2026-10-24)

- Implemented: DEC-062 general conversation, DEC-065 event key frames, DEC-066 vision model switch.
  DEC-063 (Jabra) needed no change. Own runtime refreshed per DEC-064.
- Verification: verify.py 21/21 jobs, 420 feature tests. The real-model general tests needed a prompt
  correction: unnamed follow-ups and visual intents were misclassified at first.
- Independent review caught a critical privacy leak in the first version: private advice running
  under the general mode. Fixed and re-reviewed. Lesson L-2026-10-24-1.
- Live: dialogue mode general, models ready, 2 event frames kept. Throughput not lower on qwen3.5:9b.
  No live spoken general reply yet, because nobody addressed Butler by name in the window.
- Open: I-27 live general reply, REQ-010/F-004 real owner dialogue (DEC-067), shared-model dialogue
  latency, and the pre-existing multi-hour analysis backlog.
- Git/GitHub items waived by DEC-005 (no repository).


---
## PLAN — Butler v2: единая двухсистемная архитектура (2026-10-23, аудит + решения Бориса)

Документ: `docs/Butler-Architecture-v2.md` (заменяет `docs/AI-Butler-Architecture.md`).
Решения Бориса 2026-10-23: только архитектура и план (без реализации в этой сессии, кроме
хотфикса wake); System 1 = локальные ONNX + свои головы, Jev (TypeSafe) при низкой уверенности;
System 2 = Codex gpt-6.1-sol; апгрейд OpenClaw как Phase 0; клоны = отдельные агенты +
butler-core + генератор; life-capture: сырое только локально, в облако — сводки; язык документа — русский.

- [x] Аудит: репозиторий, живой workspace, платформа и клоны (3 субагента) → разделы 1.1–1.3 документа
- [x] Research System One: TypeSafe Jev (/v1/systemone), Decision Models s1-llm-auto-router, Laya → разделы 4.4, 16
- [x] Хотфикс B1: `lib/dispatch.py` NODE_BIN и `bin/butler-notify` → nvm Node 22.22.3 (бэкапы
      `*.bak-node24-simdjson-2026-10-23`); проверка: `butler-notify` отправил TG message 13333
- [x] `docs/Butler-Architecture-v2.md` написан; `tasks/lessons.md` дополнен L-2026-10-23-1/-2
- [ ] Ревью документа Борисом; ответы на открытые вопросы (раздел 15)
- [ ] Phase 0 — гигиена и апгрейд OpenClaw (чеклист в документе, раздел 14)
- [ ] Phase 1 — `brain/` + `butler-core`
- [ ] Phase 2 — events.db + System 1 (reflex) + плагин/демон
- [ ] Phase 3 — единая память
- [ ] Phase 4 — реестр проектов
- [ ] Phase 5 — ambient как вход шины, голос/текст на Mac
- [ ] Phase 6 — генератор персон
- [ ] Phase 7 — проактивный цикл
- [ ] Phase 8 — безопасность (ngrok → tunnel, ACP trust)

### Review (2026-10-23)
- Подтверждённые живые поломки B1–B10 перечислены в документе 1.2; исправлена только B1 (по явному
  одобрению), остальные — в Phase 0.
- Старые документы (`AI-Butler-Architecture.md`, `OpenClaw-first…`, пайплайн) помечены к архиву в
  документе, физически не перемещены — ждём ревью.
- Память Claude: исправлена ложная запись про `gemma4-brain` (в Ollama только `gemma3:4b` и
  `embeddinggemma`).

---
## PLAN — Bamberg News quality upgrade (2026-07-20, approved «всё кроме №3 и №7»)

- [x] №1 Коллектор: `lib/bamberg_sources.py` + `bin/bamberg-collect` — RSS (город,
      inFranken, полиция) + DWD через Bright Sky (прогноз+предупреждения) →
      evidence-пакет `state/evidence/<date>-<slot>.json`; шаг в крон-промптах
- [x] №2 Гиперлокальность: правила в worker-промпте (район родителей, Apotheken-
      Notdienst, праздники/закрытия)
- [x] №4 Преемственность: `state/covered-stories.json` + правила (вечер = «что
      изменилось», вс = недельный итог)
- [x] №5 Fact-check: второй adversarial-проход в крон-промпте перед рендером
- [x] №6 Живые данные: line-график погоды из пакета; `bin/bamberg-map` — OSM-фрагмент
      с пином и атрибуцией
- [x] №8a B-roll библиотека (47 фото, 10 тем, CC-лицензии): Wikimedia Commons/Openverse (CC) фото+клипы Бамберга →
      `assets/broll/` + manifest с тегами и лицензиями
- [x] №8b Ken Burns: рендерер — `visual.mode="broll"` (фоновое видео/пан-зум по фото
      под карточкой); синхронно в implementation/news-video, butler, bamberg
- [x] №8c Погодные motion-фоны (rain/snow/sun/fog) по фактической погоде (стили в motion-cache)
- [x] №8d Veo интро/аутро: сгенерированы ($1.20), в кэше assets/veo-brand/{intro,outro}.mp4,
      подключены в промпт. Причина отказов: мусорный GOOGLE_API_KEY + дубли в ~/.zshrc —
      вычищено (бэкап .zshrc.bak-pre-gemini-fix); SDK google-genai обновлён 1.56→2.12
      (новый формат ключей AQ.*)
- [x] Тесты (bamberg 11/11, butler 20/20) + broll-рендер проверен + промпт переписан
      (новые секции: законы ФРГ/Бавария/город, мир+экономика, наука; пустые секции пропускаются)

---
## PLAN — YouTube-деплой news-video после подтверждения Boris'а (2026-07-19, goal-directive)

Цель: утренние/вечерние выпуски и research-видео публикуются на персональный
YouTube-канал Boris'а ТОЛЬКО после его подтверждения; команда «Задеплой это
видео на YouTube» выполняет загрузку конкретного run'а.

- [x] `lib/youtube.py` — OAuth device flow (без новых зависимостей, чистый `requests`),
      токены в `~/.openclaw/credentials/youtube/`, resumable upload, идемпотентная
      квитанция `publish/youtube.json` (паттерн `publish_run`), валидация чексумм run'а
- [x] `bin/butler-youtube` — CLI: `setup` (инструкция), `auth`, `status`,
      `upload <run-dir>` (+ `--privacy`, `--title`, `--approve-upload`, `--dry-run`),
      `upload-file <mp4> --title …` для произвольных видео
- [x] AGENTS.md + CLAUDE.md (workspace-butler, синхронно): политика — YouTube-загрузка
      только после явного подтверждения Boris'а; маппинг фразы «задеплой … на YouTube»;
      butler-youtube в списке CLI
- [x] Проверка: `butler-youtube status`, `upload --dry-run` на последнем run'е
- [x] Инструкция Boris'у по получению ключей (Google Cloud → YouTube Data API v3 →
      OAuth client «TVs and Limited Input devices») — в итоговом отчёте + `butler-youtube setup`

### Round 2 (2026-07-19, вечер) — директивы Boris'а
- [x] Rich visuals + image sourcing (лицензии!) — SKILL.md п.6 + worker-промпт п.9
- [x] Война: только цифры/факты, не лид — SKILL.md, worker-промпт, Interests.md (`not`)
- [x] Автопубликация daily-новостей на YouTube (standing auth) — AGENTS.md/CLAUDE.md
      (§ YouTube deployment + task-done flow), SKILL.md шаг 12; research/lecture — по подтверждению
- [ ] БОРИС: создать брендовый канал «AI Butler» (youtube.com/channel_switcher) → затем re-run `butler-youtube auth`, выбрав новый канал
- [ ] После re-auth: проверить `butler-youtube status` (канал = AI Butler); при необходимости перегенерить audit-PDF с новым channel ID
- [x] Автоподбор кегля против наложений: `_draw_fitted` в lib/news_video.py —
      заголовок/body упираются в верх инфо-панели (или чипов/скрима), стат-подпись
      и субтитры «ГОЛОС» вписываются в свои рамки; стресс-тест карточек чистый,
      контрольная короткая карточка без изменений, 20/20 тестов зелёные
- [ ] Идея на потом (нужно одобрение): эмодзи/пиктограммы в карточках через Apple Color Emoji в Pillow

### Review (2026-07-19)
Реализовано без новых python-зависимостей (только `requests`). Гейты проверены:
upload без `--approve-upload` → отказ; несуществующий run → отказ; dry-run на
`weekly-2026-07-17` выдаёт корректные title/description (25 MB, sha совпадает).
Осталось на стороне Boris'а: получить OAuth-ключ (см. `./bin/butler-youtube setup`),
положить `client_secret.json`, запустить `auth`. До прохождения аудита Google
API-загрузки принудительно становятся `private` — форма аудита в инструкции.

---
## PLAN — Второй мозг: gemma4-brain + Obsidian Copilot + семантический recall Phase 6 (2026-07-03, APPROVED)

Полный план: /Users/boris/.claude/plans/validated-exploring-zebra.md

### Часть A — ollama
- [x] `ollama pull embeddinggemma`
- [x] Создать `gemma4-brain` (FROM gemma4:12b, num_ctx 32768)
- [x] `OLLAMA_ORIGINS "app://obsidian.md*"` + перезапуск ollama

### Часть C — Phase 6 (батлер)
- [x] `lib/embeddings.py` — чанкер, sqlite-индекс `state/memory-index.db`, ollama-клиент, CLI
- [x] Полный билд индекса: 982 файла → 6273 чанка, 32.8 MB, 11.4 мин
- [x] `lib/memory.py` — гибридный recall, scope semantic, `--no-semantic`, `BUTLER_NO_SEMANTIC`
- [x] `bin/butler-reindex` + usage-комментарий в `bin/butler-recall`
- [x] Cron `semantic-reindex-nightly` 03:30 CT (через `openclaw cron add`, id 12c0531a; бэкап jobs.json.pre-semantic-reindex-2026-07-03)
- [x] CLAUDE.md + AGENTS.md (Search invariant, синхронно) + classifier-worker-prompt.txt (шаг 2b)

### Часть B — Obsidian
- [x] Установить Copilot 3.3.3 в KnowledgeDB/.obsidian/plugins/copilot + community-plugins.json (бэкап .pre-copilot-2026-07-03)
- [x] Инструкция Boris'у: провайдер Ollama, модели, первая индексация (в итоговом отчёте сессии)

### Verification
- [x] embed «привет» → 768-dim unit vector; gemma4-brain создана
- [x] RU-запрос «экономика ИИ кодинга» → 3 research-заметки, которые substring-grep не находит
- [x] Кросс-язычный: RU «план сайта интернет-магазина и блога» → EN «Development Plan for a Modern AI-Assisted React Website…» top-1
- [x] Деградация: ollama killed / db удалён / BUTLER_NO_SEMANTIC=1 → keyword-поведение, exit 0, без шума
- [x] Инкрементальный reindex: 1 изменённый файл за 0.3 с

### Review
- Реализовано по плану. Отклонения:
  1. Cron добавлен через `openclaw cron add` (id 12c0531a), а не правкой jobs.json — gateway не перечитывает файл на лету; ручная правка откачена.
  2. `embed_query` timeout 5с → 10с: холодный старт ollama (загрузка модели после рестарта) не укладывался в 5с — семантика молча отваливалась.
  3. Багфикс в `_merge_semantic`: несколько чанков одного файла стакали бонус +0.15 (score доходил до 3.02); теперь дедуп до лучшего чанка на файл, бонус один раз при согласии keyword+semantic.
- Находки:
  - Реального бинаря `rg` в системе НЕ БЫЛО — butler-recall всегда работал через Python-fallback (~13 с холодный). По одобрению Boris'а поставлен ripgrep 15.1.0 (brew): keyword-канал 0.37 с, гибрид целиком 0.87 с. Попутно: `_rg_bin()` ищет бинарь и в /opt/homebrew/bin (cron с минимальным PATH), а rg ограничен `-g '*.md'` — без этого он читал evicted-вложения из iCloud (33 с и таймаут).
  - Documents (и vault) в iCloud: dataless-файл может блокировать чтение на минуты при первом касании; полный реиндекс материализовал весь индексируемый корпус.
  - Билд индекса 11.4 мин (не 2–5 из оценки): мелкие файлы → мелкие HTTP-батчи. Некритично: разово, инкремент 0.3 с.

---
## PLAN — Message ingest: Telegram + WhatsApp → research/projects (2026-05-30, ANALYSIS)

**Goal (Boris)**: ingest his Telegram channels (news → research) + Telegram/WhatsApp project chats (e.g. VIVA → project notes). Classify, associate chat↔project, record.

**Feasibility (verified via `openclaw channels`)**:
- Butler is a Telegram BOT → CANNOT read Boris's subscribed channels or personal chats (`readAllGroupMessages=false`, no Telegram-user channel in OpenClaw catalog).
- WhatsApp IS in OpenClaw catalog (linked-device) but not installed.
- → Reading Boris's own message streams needs a **Telegram user-client (MTProto userbot)** + a **WhatsApp linked device**. Not bot-doable.

**Decisions (Boris 2026-05-30)**: channels = MIX (public+private) · access = CONNECT TG + WhatsApp (full personal) · chat↔project = ALLOWLIST + semantic within.

**Architecture (recommended — separate ingest service feeding EXISTING butler primitives; don't touch openclaw bot/workspaces)**:
- `tg-userbot` (Telethon, MTProto, logged in as Boris) — event handler on new messages:
  - allowlisted NEWS channels → cheap pre-filter (keywords/Interests.md) → if research-worthy → `butler-research capture --source telegram-channel`.
  - allowlisted PROJECT chats → batch/extract → `Projects/<name>/` via `lib/vault` (project from allowlist + semantic).
  - everything else IGNORED (privacy: only allowlisted sources processed).
- WhatsApp linked device → same allowlist→project flow (openclaw-native channel vs separate bridge — DECIDE in Phase 3).
- allowlist `state/ingest-sources.json` (chat/channel id → role news|project:<name>); `butler-ingest` CLI to curate ("this chat = VIVA").
- secrets: TG api_id/api_hash + session string in mode-600 file (NOT vault, NOT git); WhatsApp session likewise.
- cost control: cheap pre-filter before any LLM; project chats summarized per-chat-per-day, not per message.

**Phases**: 1) TG userbot + news→research. 2) TG project chats→Projects/. 3) WhatsApp.

**BLOCKING before build**:
- NEW DEPENDENCY: **Telethon** (Python MTProto) — needs Boris approval (global rule: no new libs without OK).
- Boris must: create TG API creds at my.telegram.org (api_id/api_hash) + do a one-time interactive login (phone code) → session string. I cannot do the login.
- Conscious acceptance: userbot = full account access + Telegram ToS gray area.

**STATUS: APPROVED 2026-05-30 (Telethon, scaffold Phase 1). Phase 1 scaffold BUILT + tested (non-Telegram parts).**

### Phase 1 build result (2026-05-30)
- Telethon 1.43.2 installed (pinned interpreter `/opt/miniconda3/bin/python3` — has telethon+pyyaml+lib).
- NEW `lib/ingest.py` — allowlist (`state/ingest-sources.json`), cheap interest pre-filter (SEED_KEYWORDS + Goals/Interests.md), `handle_message` routing news→`research.capture`, project→Phase-2 stub. Privacy: only allowlisted sources processed.
- NEW `bin/butler-ingest` (map/list/remove/status/test-filter), `bin/tg-userbot` (Telethon runner + `--discover`), `bin/tg-userbot-login` (one-time interactive login → mode-600 secrets).
- NEW `deploy/ai.openclaw.tg-userbot.plist` (launchd template — load AFTER login).
- AGENTS.md/CLAUDE.md updated (ingest section + CLI).
- TESTED: allowlist map/list, pre-filter (worthy vs not), news routing → research queue capture, non-allowlisted ignored. Test artifacts cleaned.
- LIVE (2026-05-30): Boris logged in (account boristsek, 2FA passed despite a transient "Server closed connection" — session verified valid). 6 AI channels mapped as news (the_ai_architect, Нейроцех, ИИволюция, NeuroNook, QuickRise_Ai, AIjobdesigner). Service running via launchd `ai.openclaw.tg-userbot` (pid 90213).
- DAILY AUTO-REFRESH added (Boris: "обновляй список каждый день"): userbot re-scans broadcast channels every 24h + at startup, auto-adds newly-relevant ones as news (title-marker heuristic), notifies Boris (silent). Fixed a greedy-substring bug: "ai" matched "Ukr**ai**ne" → 2 war channels wrongly added; now "ai" uses non-letter boundaries (`channel_is_relevant` BOUNDARY vs SUBSTRING markers). Removed the 2 false positives. Lesson L-2026-05-30-3.
- Phase 2 BUILT + tested (2026-05-30): vault policy gets a narrow allow rule for `Projects/*/Chat Digests/**` + source_metadata (Boris approved policy edit). `lib/ingest.py` buffers `project:` chats (workspace, non-vault) → `bin/butler-ingest buffers|buffer-read|digest-save`. Cron `project-digest-daily` (13:00 CT) wakes butler to summarize buffers → `Projects/<name>/Chat Digests/<date>.md` + Telegram summary. AGENTS.md/CLAUDE.md updated. Tested buffer→digest→vault→clear, artifacts cleaned. AWAITING Boris: map real project chats (`butler-ingest map <chat> project:<name>`) — which chats = VIVA / Sirius Sound / etc.
- Phase 3 (WhatsApp) IN PROGRESS (2026-05-30, Boris accepted ban risk on personal number):
  - Feasibility: OpenClaw WhatsApp = Baileys linked-device; consume inbound cheaply via `message_received` plugin hook (no agent turns). Consumer = a small custom OpenClaw plugin → lib/ingest (platform-agnostic already).
  - DONE: OpenClaw updated 2026.5.26 → **2026.5.27** (required by @openclaw/whatsapp plugin). Verified post-update: version, gateway pid, both TG bots enabled, all 9 crons intact, tg-userbot unaffected. Config backed up (openclaw.json.pre-update-2026-05-30).
  - DONE: installed `@openclaw/whatsapp@2026.5.27` (→ ~/.openclaw/extensions/whatsapp), gateway restarted, plugin loaded. Set safe channel policies (dmPolicy/groupPolicy allowlist, empty; NO binding → no agent routing).
  - NOTE: `pluginHooks.messageReceived` is a plugin-contributed config key (core `config set` rejected it as additional prop) — set it when wiring the consumer (likely direct openclaw.json edit or once plugin schema merges).
  - NEXT — Boris: `openclaw channels login --channel whatsapp` → scan QR. THEN: build message_received consumer plugin → lib/ingest, enable pluginHooks, map WA project chats (VIVAA[Dev/Таня/Vivaa-укр/Ира/Ярик/Алиса], LegaWrite[Ростик], broker-fabrik[Paul Nutlis], b-cells[Оля Калинина]).

---

Goal: scaffold the structure described in `OpenClaw-Multi-Agent-Coding-Pipeline.md` for one real project (`broker-fabric`), wired for Anthropic Claude + per-project Telegram bot + ACP workers + webhooks plugin.

## Scope decisions (from interview)
- Projects: **broker-fabric** only (one real, repo at `/Users/boris/github.com/broker-fabric`).
- Models: **Anthropic Claude** (Sonnet for main, Haiku for orchestrator, Claude via ACP for heavy work).
- Bots: **per-project** (user creates in BotFather, gives tokens).
- Webhook tunnel: **ngrok** (user runs `ngrok http 18789`).
- Telegram user id: user will provide once instructed how to obtain.

## Decisions I'm making (revertible)
- Preserve existing top-level `channels.telegram.botToken` (the current `@8443482001` bot). Add `accounts.broker-fabric` as a new per-project bot via env-ref.
- Do **not** remove existing `agents.defaults.model = openai/gpt-5.5`. Override per-agent in `agents.list[broker-fabric].model`.
- Keep current `auth.profiles.openai-codex:*`. Add `auth.profiles.anthropic-api:t.boris@gmail.com` alongside.
- Workspace path: `~/.openclaw/workspace-broker-fabric/` (separate from default `~/.openclaw/workspace/`).
- `checkout/` inside workspace = **symlink** to `/Users/boris/github.com/broker-fabric`, not a re-clone.
- `permissionMode: approve-all` for `acpx` (per doc, MVP). User can tighten later.
- Use `openclaw config patch` for the JSON edit (validated atomic write, no risk of breaking gateway).

## Steps
- [x] Read existing `~/.openclaw/openclaw.json` and current schema
- [x] Create workspace dir + AGENTS.md / SOUL.md / USER.md (Russian-language defaults)
- [x] Create 6 skill dirs under `workspace-broker-fabric/skills/`
- [x] Create empty `specs/`, `runs/` and `checkout` symlink
- [x] Write `~/.openclaw/.env.template` with placeholders
- [x] Write patch JSON5 file and validate via `openclaw config patch --dry-run`
- [x] User filled `.env` and provided TG user ID `253483520`
- [x] Patched `allowFrom: [253483520]` into `openclaw.patch.json5`
- [x] Snapshot of pre-patch config saved at `~/.openclaw/openclaw.json.pre-broker-fabric-patch`
- [x] Applied patch (35 ops)
- [x] Installed `@openclaw/acpx` plugin
- [x] Restarted gateway (new pid 15561, state active)
- [x] Verified: agent `broker-fabric` registered (Sonnet), binding active, bot `@bt_broker_fabric_bot` works, both acpx + webhooks plugins enabled
- [x] Write GitHub Actions workflow + SETUP.md
- [x] Run `openclaw config validate` + `openclaw doctor --lint`
- [x] **Did NOT restart gateway** (no patch applied yet — gateway untouched)

## Review

**Created**
- `~/.openclaw/workspace-broker-fabric/`
  - `AGENTS.md`, `SOUL.md`, `USER.md`
  - `skills/{gather-spec, orchestrate-pipeline, review-feature, test-and-coverage, update-docs, deploy-to-main}/SKILL.md`
  - `specs/`, `runs/` (empty)
  - `checkout` → symlink to `/Users/boris/github.com/broker-fabric`
  - `SETUP.md` — 6-step user playbook
  - `build-and-notify.yml` — GH Actions workflow template
- `~/.openclaw/.env.template` — secret placeholders
- `/Users/boris/Projects/SoftDevPipeline/openclaw.patch.json5` — validated config patch (35 ops)

**Untouched (preserved)**
- `~/.openclaw/openclaw.json` — no writes. Existing gateway/auth/codex/telegram top-level/perplexity all intact.
- Existing top-level Telegram bot `8443482001` — kept (will co-exist with per-project bot once added).
- Gateway is **not** restarted.

**Schema verification**
- `openclaw config schema` consulted directly; every field in patch matches real schema.
- Doc claims that DIDN'T match reality and were corrected:
  - Doc puts `tools.alsoAllow` on agents.list entries — not in schema, removed.
  - Doc puts `agents.list[].sandbox` per-agent — exists but uses `agents.defaults.sandbox` shape, deferred to Phase 6.
- Doc claims that DID match: ACP block, plugin entries shape, bindings, telegram.accounts, subagent depth-2.

**Dry-run result**
- Schema: ✅ pass
- Resolvability: ✅ refs well-formed (2 of 2)
- ⚠ Will block apply until `BROKER_FABRIC_BOT_TOKEN` and `BROKER_FABRIC_CI_SECRET` exist in `~/.openclaw/.env`.

**User next steps** (full list in `SETUP.md`)
1. Create bot in BotFather → put token in `~/.openclaw/.env`
2. Get TG user ID via @userinfobot → replace placeholder in patch file
3. Fill `ANTHROPIC_API_KEY` + generate `BROKER_FABRIC_CI_SECRET`
4. `openclaw config patch --file ./openclaw.patch.json5` (after step 1-3)
5. `openclaw gateway restart`
6. Smoke-test bot in Telegram
7. (Optional, for CI) `ngrok http 18789` + copy workflow into repo + add GH secrets

---

# Round 2 — Pipeline contract (merge-to-main / CHANGELOG / installer link in TG)

User requirements after smoke-test:
1. Every change MUST end with a Telegram message including installer download link.
2. CHANGELOG.md updated on every change (with: when, why, what request, what changed).
3. Installer link must be a clickable download URL.
4. Every change must be merged to `main`.

## Decisions captured
- **Merge**: PR + wait for `ci.yml` green + `gh pr merge --squash --auto`. No direct push to main; no force-push.
- **Installer URL**: switch `installer.yml` to publish GitHub Release (prerelease, tag `build-<short-sha>`) so DMG URL is public/clickable.
- **Docs**: CHANGELOG.md in repo root only. No separate workspace audit log.
- **Final TG msg** structure: title + PR URL + Installer URL + 3-line summary (what / AC / files+coverage).

## Changes applied
**Workspace skills** (local, applied):
- [x] `AGENTS.md` — added hard pipeline rules, flow steps 1-6, three failure-mode templates.
- [x] `skills/orchestrate-pipeline/SKILL.md` — added CHANGELOG verify (step 7), git push+PR+auto-merge (steps 8-9), merge-status polling (step 11), webhook resume contract (step 12).
- [x] `skills/deploy-to-main/SKILL.md` — rewritten: only PR + `--squash --auto --delete-branch` strategy, explicit failure modes.
- [x] `skills/update-docs/SKILL.md` — CHANGELOG.md mandatory, fixed format, append-only, `#PR_NUMBER_PLACEHOLDER` post-merge replacement.

**Repo files** (uncommitted, awaiting user commit):
- [x] `broker-fabric/.github/workflows/installer.yml` — replaced upload-artifact with `softprops/action-gh-release` (prerelease, fail_on_unmatched_files); added DMG URL extraction + success/failure notify steps. Original was untracked locally.
- [x] `broker-fabric/CHANGELOG.md` — bootstrapped with header + format spec.

**Cleanup**:
- [x] Deleted superseded `workspace-broker-fabric/build-and-notify.yml` template.

**Docs**:
- [x] `SETUP.md` — added section 7 (repo prerequisites: allow auto-merge, protect main with required status check, GH secrets) and section 8 (new pipeline contract).

## What user must do
1. **GitHub repo settings**: enable Allow auto-merge + protect `main` with required check `build-and-test`. SETUP.md §7.1, §7.2.
2. **Commit the two new repo files** to `main` (clean commit — don't sweep in unrelated WIP).
3. **GH repo secrets**: confirm `OPENCLAW_WEBHOOK_URL` + `OPENCLAW_WEBHOOK_SECRET` exist.
4. **No OpenClaw restart needed** — only skill files changed; gateway picks them up per-session.

---

# Round 3 — End-to-end CI → OpenClaw webhook verification

## Problems found and fixed (in commit order)
1. **electron-builder auto-publish** — bombed on missing `repository` in package.json. Fix: split `pnpm dist` into `build:prod && electron-builder --publish never`. Commit `c0c359f3` → `0d784d3a`.
2. **GH secret stored as literal `-`** — `gh secret set --body -` was interpreting `-` as the value, not "read stdin". Fix: re-set secret via stdin only, no `--body` flag. Manual `gh secret set` call.
3. **URL stored as GH secret over-redacted** — log redaction broke curl flags. Fix: switched `OPENCLAW_WEBHOOK_URL` to a non-secret `variable` so curl args are visible in logs. Commit `8bfed5ce`.
4. **Payload schema mismatch** — webhooks plugin rejected `metadata` key. Fix: real schema for `create_flow` accepts `goal` + `stateJson` (stringified JSON). Commit `5e40fdce`.
5. **Terminal `status` rejected by create_flow** — only `queued|running|waiting|blocked` allowed at creation. Reverted. Commit `f077a838`.

Final installer.yml is on main as of `f077a838`. End-to-end run `26140451820` is fully green.

## What now actually works
- Push to main → `installer.yml` runs on macOS runner
- pnpm build:prod + electron-builder produce `StrikeDesk-1.2.53-arm64.dmg`
- `softprops/action-gh-release` publishes prerelease `build-<short-sha>` with DMG attached → public download URL
- Notify-success step POSTs `{ action: "create_flow", goal: ..., stateJson: ... }` to OpenClaw webhook
- OpenClaw `webhooks` plugin returns 200 + creates a managed TaskFlow attached to `agent:broker-fabric:main` with all installer metadata in `stateJson`

## Architectural gap (not blocking, but worth noting)
- Webhook-created flow is `queued` and never auto-transitions to terminal — needs the broker-fabric agent to actively notice the flow and either (a) post the final TG message from its `stateJson`, or (b) call `finish_flow` to mark it done. The skills (`AGENTS.md`, `orchestrate-pipeline`) describe this intent but real end-to-end TG delivery is the next thing to validate by running an actual pipeline from Telegram.
- The user's first real pipeline run via TG (`35db77e8-...`, the StrikeDesk AccountSummary bugfix) succeeded outside our webhook flow — that ran via direct ACP without the installer notify path.

## GH state added in this round
- `gh variable set OPENCLAW_WEBHOOK_URL` (plain text — ngrok URL)
- `gh secret set OPENCLAW_WEBHOOK_SECRET` (64 hex chars, matches `~/.openclaw/.env`)

---

# Round 4 — Full installer bundle (.pkg backend + .dmg UI)

User reported: "installer включает только strike desk а не весь broker fabric — почини".

## What was wrong
- Old installer.yml ran only `pnpm exec electron-builder` → only `StrikeDesk-*-arm64.dmg`.
- The 10 Go services (execgw, orderrouter, risk, marketdata, portfolio, projections, signal, strategy, reconciliation, controlplane), the `brf` CLI, `nats-server`, and deploy scripts were never packaged.
- Repo already has `make installer-pkg` → `deploy/installer/build-pkg.sh` which produces `dist/BrokerFabric-<version>.pkg` with all of the above. CI just wasn't using it.

## What I did
- Rewrote `.github/workflows/installer.yml` to:
  - Add `actions/setup-go@v5` with Go 1.25.
  - Compute the release tag FIRST (so `PKG_VERSION=build-<sha>` can be passed to make).
  - Run `make installer-pkg` → `dist/BrokerFabric-build-<sha>.pkg`.
  - Keep the DMG build (split `pnpm dist`).
  - Publish BOTH artifacts as assets of one prerelease Release via `softprops/action-gh-release@v2`.
  - Extract `pkg_url` AND `dmg_url` separately from `steps.publish.outputs.assets`.
  - Notify-success payload `stateJson` now carries `pkgUrl` + `dmgUrl` (was `installerUrl`).
- Updated `~/.openclaw/workspace-broker-fabric/AGENTS.md` to:
  - List both artifacts in the hard-rules section.
  - Final TG message template now has two installer lines:
    ```
    📦 Backend (.pkg): <pkg_url>
    💻 UI (.dmg):     <dmg_url>
    ```
  - "If pkgUrl or dmgUrl missing in stateJson, omit that line — never invent placeholder URLs."

Commit `def89e22` triggered run `26142393797`. All steps green.

## Verification
- Release `build-def89e2` has 3 assets: `BrokerFabric-build-def89e2.pkg` (85.5 MB), `StrikeDesk-1.2.53-arm64.dmg` (126.1 MB), `StrikeDesk-1.2.53-x64.dmg` (130.3 MB).
- OpenClaw flow `9bafaee9` (status: queued) has correct `pkgUrl` + `dmgUrl` in stateJson.
- Bonus: electron-builder produced both arm64 + x64 DMGs. Workflow currently picks the first by jq `.[0]` (arm64). If we want both in the TG message, extend stateJson with `dmgArm64Url` + `dmgX64Url`. Deferred.

---

# Round 5 — Final TG message delivery bridge (post-mortem of dxlink-fix run)

## Symptom
User pushed dxlink bug to bot via TG → bot ran full agentic pipeline → CI green → PR #5 auto-merged → `installer.yml` signed + notarized + published Release `build-486642d` → webhook POSTed to OpenClaw → flow `c25dd388` created. **Bot never sent final TG message with installer links.** User had to manually ask "what about deploy / tests / docs / code reviewer?".

## Root cause
Webhook plugin in `openclaw.json` is hard-coded with `sessionKey: "agent:broker-fabric:main"`. User's actual TG conversation lives on `agent:broker-fabric:telegram:direct:253483520`. Two different sessions. Agent on TG-session never sees the queued flow lying on main-session.

11 queued installer flows had been accumulating since first build (May 19 22:55) — all orphaned.

## Fix decisions (interview)
- Architecture: **C — dual-path documented**. Don't enforce agentic-only; both paths land at installer.yml.
- Deploy: **no auto-deploy**. User installs manually.
- dxlink bug: **already fixed by bot** (PR #5, commit 486642d, in Release build-486642d). User just needs to re-install pkg.
- Notify delivery: **B — agent self-checks** via pre-reply hook (no gateway restart, no hard-coded session IDs).

## Changes applied this round
- **AGENTS.md**: added "Pre-reply hook — announce pending installer builds" section above the existing "Pipeline flow". Procedure: list queued flows with controllerId `webhooks/broker-fabric-ci` → post structured TG message per flow → `openclaw tasks flow cancel <flowId>` to mark done. Silent on errors.
- **SETUP.md §8**: rewritten as "Two paths: agentic vs manual push". Documents what each path includes/skips. §8.3 explains the bridge mechanism.
- **Cleanup of OpenClaw flows**: cancelled 11 stale queued flows (3 failed + 8 succeeded), kept only `c25dd388` (latest, dxlink fix) so the user can verify the new hook works on the next TG message.

## What the user does to verify
1. Re-install pkg: download from `https://github.com/Mobile-Mind-AI/broker-fabric/releases/download/build-486642d/BrokerFabric-build-486642d.pkg`, `sudo installer -pkg ... -target /`, restart `brf start --profile default-2`.
2. Send any message to bot in TG (e.g. "привет"). Bot should announce the queued flow `c25dd388` with both URLs, then respond normally. Flow gets cancelled.
3. Trigger next pipeline run (push commit or new bot task). When installer.yml finishes, next TG message will surface the new build's URLs.

---

# Round 6 — CHANGELOG migration + docs validity + architect-mode gather-spec

## Trigger
User feedback:
- "CHANGELOG.md станет огромным — лучше храни в docs/changelog/..."
- "also in update docs create step to verify validity of a documentation. keep it always up to date"
- "Мне ещё непонятен архитектор-агент. Он должен задавать много вопросов о том, как и что имплементировать. ... Он должен задавать мне вопросы, пока полностью не поймёт, что именно нужно имплементировать и как."

## Decisions captured
- File naming: `docs/changelog/<YYYY-MM-DD>-PR-<n>-<slug>.md` (sortable, traceable to PR)
- Root `CHANGELOG.md`: deleted, README gets pointer to `docs/changelog/`
- Backfill: PR #3 + PR #5 + PR #6 (existed in old CHANGELOG OR was missing)
- Doc validity: validation step inside update-docs (schema, PR/SHA existence, files-match-diff, index integrity, freshness grep)
- gather-spec: rewrite to be much more demanding — depth checklist, more required fields, anti-shortcut rules

## Changes applied this round

### Repo files (uncommitted — user reviews before commit)
- ✅ `docs/changelog/` created with 4 files:
  - `2026-05-19-PR-3-critical-backend-fixes.md` (migrated from CHANGELOG)
  - `2026-05-20-PR-5-fix-dxlink-numeric-version.md` (new — was missing!)
  - `2026-05-20-PR-6-vertical-scale-ruler-flat.md` (migrated, sha resolved to `a0012908`)
  - `README.md` — index, reverse-chrono, instructions for skill
- ✅ Root `CHANGELOG.md` DELETED
- ✅ `README.md` — added pointer line: "Release notes: see [docs/changelog/](docs/changelog/)"

### Workspace skills
- ✅ `skills/update-docs/SKILL.md` — full rewrite:
  - 3 mandatory steps: write per-PR file → refresh index + diff-derived docs → validate
  - Step 3 validation: schema check (required fields), PR/SHA existence (`gh pr view`, `git cat-file -e`), files-match-diff, index integrity, cross-doc freshness grep
  - Output JSON now has `valid: bool` + `validation: {...}` block; orchestrator MUST NOT merge if `valid: false`
- ✅ `skills/gather-spec/SKILL.md` — full rewrite:
  - New required fields: `affects_data`, `edge_cases` (≥3), `failure_modes` (≥3 with condition+desired_behavior), `alternatives_considered`, `observability`, `rollback_plan`
  - Conversation rules: no vague references, Y/N → follow-up WHY/HOW, no silent defaults, push back on small AC lists
  - Depth checklist: 6 self-check questions before SPEC READY
  - "Bad spec smells" anti-pattern list
  - Pushback rule: when user says "just do it", refuse once with reason; on second insist, accept but mark `(rushed — user accepted incomplete)`
- ✅ `AGENTS.md` Pipeline flow:
  - Step 1: "Invoke gather-spec IMMEDIATELY and FULLY — no exceptions" + reasoning ("every time we skipped, we made the wrong thing")
  - Step 2: explicit prohibition — orchestrator NEVER spawned without YAML spec on disk

---

# Round 7 — non-bypassable pipeline + product-language architect

## Trigger
Boris feedback:
- "pipeline всегда включает merge и push, весь цикл до получения ссылки на новый билд. Бот вдруг начал спрашивать «Готова? Merge нужен?» Конечно, нужен!"
- "Человек, который пользуется этим, не должен хорошо понимать структуру или архитектуру. Он должен говорить, что хочет, и оркестратор, при помощи вопросов, должен понять, как его желание мэппится на существующую архитектуру."
- "Задай ему уточняющие вопросы и подготовь промпт, чтобы сделать и новый код написать, и тесты написать, и пробежаться по всем тестам, и push, и merge, и всё-всё: code review и документация, обязательные части всего этого процесса."

## Audit findings (3 real gaps)
1. **gather-spec asks Boris technical questions.** Required fields included `scope.affects_packages`, `scope.affects_apis` etc — Boris can't fill these without learning the codebase. Depth checklist mentioned "function signature, JSON schema" as if Boris would provide them.
2. **orchestrate-pipeline had escape hatch.** Step "if `gh pr merge --auto` rejected → return to main, ask user". This was an "ask Boris" doorway. Also stages weren't listed explicitly as mandatory.
3. **AGENTS.md had no top-level "MANDATORY STAGES, NEVER ASK PERMISSION" block.** Pipeline contract was scattered across sections; bot could rationalize asking by reading some sentence as optional.

## Fixes applied

### AGENTS.md (top-of-file rewrite)
- ✅ New "Who you are talking to" section: Boris is product-owner, NEVER ask technical metadata, confirm mapping in plain English
- ✅ New "MANDATORY pipeline stages — non-negotiable, never ask permission" block with 10 stages enumerated:
  - spec gathering → implementation → tests written+run → code review → documentation → push → PR open → auto-merge → wait for installer → TG delivery
- ✅ Explicit prohibition: "you NEVER ask Boris 'should I merge?' or 'ready to push?' or 'do we need tests?'. The answer is always yes."
- ✅ Pushback rule: refuse once with concrete cost, accept on second insistence but mark `(rushed)` in changelog

### gather-spec/SKILL.md (full rewrite, focus on product language)
- ✅ Header: "Boris is a product owner. He tells you what the **product** should do."
- ✅ Split required fields into TWO TABLES:
  - **Ask Boris (product language)**: title, intent, acceptance_criteria, non_goals, edge_cases, failure_modes, type (confirm)
  - **Derive yourself by reading code**: affects_packages, affects_apis, affects_data, breaking_change, constraints, alternatives_considered, test_strategy, observability, rollback_plan, deployment_notes
- ✅ "No technical questions to Boris": no asks for file paths, function names, JSON schemas, NATS subjects, library names, exception classes, regex
- ✅ Question templates: discovering intent / push for more AC / edge cases / failure modes — all in product language
- ✅ Mandatory final step: send Boris a plain-English mapping summary ("I'll make X by changing how Y works") and get confirmation BEFORE emitting SPEC READY
- ✅ Bad-spec smells list updated: includes "you asked Boris for a file path"

### orchestrate-pipeline/SKILL.md (added mandatory-stages table + tightened failures)
- ✅ New "Mandatory stages" table at top: 12 numbered stages with skill/tool + "done" definition
- ✅ Step 3 (implementer task) explicitly demands tests-first-or-co-located, full-suite-must-stay-green
- ✅ "Failure handling" rewritten into:
  - **Recoverable** (retry, rename branch, request review, conflict → re-spawn implementer): NO user asking
  - **Hard failures** (CI red post-merge, force-push needed, admin override needed): stop + report, NO user asking
  - **NEVER do** list: never ask "should we merge?", never skip a stage, never modify protected files as part of feature change

## What didn't change (was already correct)
- Pre-reply hook in AGENTS.md (announces queued installer flows)
- deploy-to-main skill (PR + auto-merge strategy was already non-bypassable)
- review-feature, test-and-coverage, update-docs skills (recently fortified in rounds 5-6)

## Verification path for Boris
After `/new` in TG (to pick up updated AGENTS.md), the bot should:
1. On any feature request → start gather-spec immediately
2. Ask in **product** terms ("what should happen when X?"), never request file paths
3. Read code itself for `affects_packages` etc
4. Send plain-English mapping summary, get confirmation
5. Emit `SPEC READY: <file>`
6. Auto-invoke orchestrate-pipeline (depth-1 subagent)
7. Run all 12 stages without ever asking "should we merge?"
8. On any stage failure: report specific cause, stop — no "what should I do?" question

---

# Round 8 — version bump + arch-review gate + reconciliation

## Triggers
- Boris: "при билде ты должен бампать версию в зависимости от типа изменения"
- Boris: "если изменение требует значительной архитектурной модификации — пришли мне сообщение и не позволяй делать это из Telegram"
- (during work): Boris ran 3 more agentic flows (PRs #7, #8, #9) — bot used cached OLD skill → wrote to root CHANGELOG.md. Needed reconciliation.

## Decisions
- **Versions**: separate backend (Go) and UI (Electron) lifecycles. Bumped from `pkg/buildinfo/buildinfo.go` (backend SOT) and `UI/StrikeDesk/app/packages/shell/package.json` (UI SOT). Standard semver per spec.type + breaking_change.
- **Release tags**: only `v<backend>` (e.g. `v1.2.46`). No more `build-<sha>` tags going forward.
- **Arch gate**: bot in TG **never proceeds** if any of 13 objective triggers fires. No override path from TG. Boris handles outside (manual git, or a different OpenClaw session).
- **Reconciliation**: migrate PRs #7-9 into `docs/changelog/` files, delete root `CHANGELOG.md`, all in one commit.

## Files committed this round (commit `30b4a49d` on `main`)
- New: `scripts/bump-version.sh` (executable, deterministic, parses spec.yaml, bumps backend/UI files independently, outputs JSON)
- New: `docs/changelog/2026-05-20-PR-{7,8,9}-...md` (migrated from CHANGELOG.md)
- Updated: `docs/changelog/README.md` (now lists PRs #3, #5, #6, #7, #8, #9)
- Modified: `Makefile` (`bump-version` target + .PHONY + help)
- Modified: `.github/workflows/installer.yml`:
  - Reads `backend` + `ui` versions from canonical files at build time
  - Tags Release as `v<backend>` (not `build-<sha>`)
  - PKG_VERSION passed to build-pkg.sh is the backend semver
  - Release name "Broker Fabric v1.2.46 (UI 1.2.53)" with structured body pointing at `docs/changelog/`
  - Webhook payload `stateJson` now includes `backendVersion` and `uiVersion`
- Deleted: root `CHANGELOG.md`

## Files in workspace (no commit — gateway picks up on /new)
- `skills/gather-spec/SKILL.md`:
  - Added "Architectural-review gate (mandatory)" section after the conversation rules and before the depth checklist
  - 13 objective triggers enumerated (breaking_change, NATS subjects, KV buckets, .proto changes, public Go interface change, cross-service > 3, new top-level dep, security/auth, CI workflows, installer pipeline, version-bump script, deletion of exports, renames in pkg/proto)
  - Procedure when a trigger fires: do NOT write spec.yaml, emit `ARCH REVIEW REQUIRED: <reasons>`, send Boris the 🛑 template message, stop. No TG-side override path.
- `skills/orchestrate-pipeline/SKILL.md`:
  - Added new mandatory stage 6: "Version bump" with bash example (parses bump-version output, commits `chore(release): bump backend v1.2.46 → v1.2.47`)
  - Stages renumbered (7=docs, 8=push, 9=PR, 10=auto-merge, 11=wait merge, 12=wait installer, 13=TG delivery)
  - Step 3 (implementer) task explicitly requires tests-along-with-code, full-suite-must-stay-green, no version skipping
  - Failure handling split into Recoverable (auto-handled) and Hard (stop+report) — explicit "NEVER do" list at the end (never ask Boris "should we merge?", never use --admin override, etc.)
- `skills/update-docs/SKILL.md`:
  - Added Backend version + UI version fields to required changelog schema
  - Step 3a validation now checks for both
- `AGENTS.md`:
  - "Who you are talking to" block: Boris is product-owner, NEVER asks for technical metadata
  - "MANDATORY pipeline stages" list (10 stages) + "Pre-stage-1 architectural-review gate" note
  - Pipeline flow step 3: explicit ARCH REVIEW REQUIRED handling — no TG override even if Boris asks
  - Final TG message template now includes `🏷  Backend v… · UI v…` line
  - Pre-reply hook template updated for versions

## Verification path
1. Boris runs `/new` in Telegram (current session has cached old skills).
2. Boris asks for a small change → bot's gather-spec asks **product** questions only.
3. After mapping, gather-spec runs arch gate:
   - If small (no triggers): emit SPEC READY → orchestrate-pipeline runs 13 stages → semver tag → URL in TG.
   - If big (any trigger): emit ARCH REVIEW REQUIRED → bot sends 🛑 block → Boris does it outside TG.
4. For the **current commit `30b4a49d`** (push that triggered an installer.yml run with new semver logic): Release should be `v1.2.46`. Boris paused my watch of that run — he can check status manually with `gh -R Mobile-Mind-AI/broker-fabric run list --workflow=installer.yml`.

---

# Round 9 — multi-user TG + match user's language

## Trigger
Boris: "Сделай возможность и другим подключаться через телеграм к боту. Только первый ID в списке мой - остальные другие. И пусть бот отвечает на том языке на котором его спросили. Права те же что и у меня - только мой ID первый."

## Changes

### `~/.openclaw/openclaw.json` (applied + gateway restarted)
- `channels.telegram.accounts.broker-fabric.allowFrom`:
  - was `[253483520]`
  - now `[253483520, 1201346669, 7851514591]`
- Other allowlisted IDs have identical pipeline rights to Boris's. arch-gate applies equally to everyone.
- Gateway restarted (new pid 25760). bot `@bt_broker_fabric_bot` still works.

### Workspace skills (no commit needed — picked up on `/new` per session)
- `SOUL.md`: removed "Russian by default" rule. Now: "Match the user's language on every reply. Detect from the user's last message. Switch between turns if the user switches." Status update examples shown in both EN/RU as guides.
- `AGENTS.md` "Who you are talking to": generalized — "speaking to product owners / power users". Boris's role explained as primary user (id `253483520`). Hard rule: "**Always reply in the language of the user's last message.** A single conversation can switch languages between turns — follow the switch."
- `USER.md`: split into "Primary user — Boris" + "Other allowlisted users" sections. Note: "you don't have a fixed personal profile for them — pay attention to how they describe themselves."
- `skills/gather-spec/SKILL.md`:
  - Rule 7 changed from "Match his language. Russian by default" → "Match the user's language on every turn. Detect from each new message — Russian, English, German, whatever they wrote. Don't default to one language."
  - Question templates: removed Russian phrasings, replaced with English+note "use the user's language".

## Out of scope (explicitly)
- Cloning the repo (it already exists at /Users/boris/github.com/broker-fabric).
- Actually creating bots in BotFather (user does this).
- Tightening ACP permissions beyond `approve-all` (Phase 6 per doc).
- TaskFlow/Lobster integration (section 10 of doc — "later").
- Multi-project clone (the structure is reusable; user adds projects later).

## Review
_(filled at end)_

---

# Round 10 — Disable broker-fabric, bring up tetyana-dyck (FamilyBuilder.io) pipeline

## Trigger
Boris:
> «Бот для Broker Fabric убери, чтобы не тратили токены. Сделай такой же бот, такую же систему для FamilyBuilder.io. Клиент — Таня (не-технический, психолог). Принимай заявки, картинки, аудио, видео. Делай dev-branch, тесты, code-review, фиксы, документация, CHANGELOG обязательно. Перед запуском оркестратор должен убедиться, что и он, и Таня одинаково понимают что нужно сделать.»

Files locally: `/Users/boris/github.com/tetyana-dyck-web` (`git@github.com:t-boris/Tetyana-Dyck-Web.git`, branch `main`).
Stack: **Next.js 15 + TypeScript + Firebase (Functions/Firestore/Hosting)**. No CI, no CHANGELOG, no tests yet.

## Decisions (approved interview)
- **Disable broker-fabric**: soft only — `channels.telegram.accounts.broker-fabric.enabled = false`. Agent, workspace, binding, repo all preserved. Reversible with one patch.
- **New workspace, existing repo**: `~/.openclaw/workspace-tetyana-dyck/` + `checkout/` symlink → `/Users/boris/github.com/tetyana-dyck-web`. No new GitHub repos. "FamilyBuilder.io" used only as product brand in bot copy.
- **Language for Tanya**: Russian for all bot↔Tanya dialog (greeting, clarifying Qs, confirmations, status, final summary). CHANGELOG / tech docs / commit messages stay English (per CLAUDE.md global rule).
- **Media pipeline (full)**: voice → STT (transcript appended to spec), photos → vision-model description in spec, video → keyframes + audio track. All raw files persisted in `runs/<flow-id>/media/`. Transcripts inlined into `spec.yaml` so orchestrator works on text.

## Architecture (mirror of broker-fabric, adapted to Tanya's stack and persona)

### OpenClaw side
1. New `openclaw.patch-tetyana-dyck.json5` in this dir (separate from existing `openclaw.patch.json5` so broker-fabric patch stays as historical record).
2. Patch adds:
   - `agents.list[+]`: `tetyana-dyck` (Sonnet primary, Haiku subagents), workspace `~/.openclaw/workspace-tetyana-dyck`
   - `channels.telegram.accounts.tetyana-dyck`: enabled, `botToken` ref `TETYANA_DYCK_BOT_TOKEN`, `dmPolicy: allowlist`, `allowFrom: [253483520, <Tanya's TG id>]` (Boris first per Round 9 convention)
   - `bindings[+]`: `route` `telegram/tetyana-dyck → tetyana-dyck`
   - `channels.telegram.accounts.broker-fabric.enabled: false` ← the kill switch
   - `plugins.webhooks.routes.tetyana-dyck-ci`: path `/plugins/webhooks/tetyana-dyck-ci`, sessionKey `agent:tetyana-dyck:main`, secret `TETYANA_DYCK_CI_SECRET`
   - Media-understanding shared models confirmed in `tools.media.models` (if absent — add minimal config with vision + audio models)
3. `~/.openclaw/.env` adds `TETYANA_DYCK_BOT_TOKEN` + `TETYANA_DYCK_CI_SECRET`.

### Workspace skills (`~/.openclaw/workspace-tetyana-dyck/skills/`)
Skill list mirrors broker-fabric's mature set; each is **rewritten for non-technical user + Next.js/Firebase stack**:

1. **`clarify-intent/SKILL.md`** (NEW — replaces gather-spec for non-technical persona). The key new piece. Rules:
   - Тон: тёплый, простой, без жаргона. Никаких слов «API», «endpoint», «deploy», «schema» — переводим в «страница», «форма», «кнопка», «как это покажется посетителю».
   - Двусторонняя проверка понимания: бот пересказывает Танино желание своими словами и **спрашивает «правильно я понял?»**. Только при явном «да» от неё → переход дальше.
   - Бот не задаёт открытых вопросов «что вы хотите?» — а предлагает **2–4 конкретных варианта** на каждом шаге («Хотите чтобы кнопка была: A) фиолетовая в углу, B) большая снизу, C) появлялась через 3 секунды?»). Это снижает когнитивную нагрузку.
   - Required spec fields (бот заполняет сам, читая код): `affects_pages`, `affects_components`, `affects_data`, `affects_functions`, `test_strategy`, `rollback_plan`. Тане — только продуктовые вопросы (intent, как должен выглядеть результат, edge cases в простом виде, что точно НЕ делать).
   - Финальный шаг: бот присылает Тане **mockup-описание словами + ссылки на media-артефакты** + «Запускаю?». Только после её «да» → emit `SPEC READY`. До этого момента — **никаких** git-веток, коммитов, запусков pipeline.
   - Arch-review gate (адаптирован): если изменение задевает Firebase rules / functions / package.json deps / next.config / схему Firestore — emit `ARCH REVIEW REQUIRED`, отправить Борису (id 253483520) уведомление в этот же бот, **не** запускать pipeline. Таня видит мягкое сообщение «Боря посмотрит и подтвердит». 
2. **`orchestrate-pipeline/SKILL.md`** — 13 mandatory stages, переделанных под Next.js:
   1. clarify-intent (already done, spec.yaml on disk)
   2. branch (`feature/<slug>` from main)
   3. implement
   4. tests written + `npm test` green
   5. lint `npm run lint` green
   6. build `npm run build` green (catches TS errors)
   7. code review (review-feature skill)
   8. version bump (semver in `package.json`)
   9. docs (`docs/changelog/<date>-PR-<n>-<slug>.md`)
   10. push branch
   11. PR open
   12. `gh pr merge --squash --auto --delete-branch`
   13. wait CI green on main → wait Firebase deploy → send Тане preview URL + summary in Russian
   "Never ask permission" rules — те же, что у broker-fabric.
3. **`review-feature/SKILL.md`** — code-review checklist for Next.js/TS/Firebase: типы, обработка ошибок, SSR/CSR, безопасность Firestore rules, отсутствие секретов в client bundle, accessibility, мобильная адаптивность.
4. **`test-and-coverage/SKILL.md`** — bootstraps test framework if missing (Vitest для unit + Playwright для E2E — выбор обоснованный для Next.js 15). Минимум: unit для функций/утилит, smoke E2E для главных страниц. Coverage > 60% к моменту merge.
5. **`update-docs/SKILL.md`** — copy-adapted from broker-fabric Round 6. `docs/changelog/<YYYY-MM-DD>-PR-<n>-<slug>.md` со схемой: when / why / what Tanya asked (original text/voice transcript link) / what changed (files+lines) / preview URL / тестовое покрытие. Index в `docs/changelog/README.md`. Validation: schema, PR/SHA exists, files-match-diff.
6. **`deploy-to-main/SKILL.md`** — PR + `--squash --auto --delete-branch`, никакого force-push, никаких прямых push в main.

### Repo bootstrap (in `/Users/boris/github.com/tetyana-dyck-web`, separate clean commit)
- `.github/workflows/ci.yml`: install → lint → test → build (matrix: node 20)
- `.github/workflows/deploy.yml`: on push to main → Firebase deploy (Hosting + Functions) → POST to OpenClaw webhook with preview URL
- `docs/changelog/README.md` + bootstrap file for «Initial pipeline setup»
- `CHANGELOG.md` НЕ создаём (Round 6 урок: сразу `docs/changelog/`)
- `tsconfig` стенд для тестов, `vitest.config.ts`, `playwright.config.ts`, минимум 1 unit + 1 E2E smoke
- `README.md` — добавить раздел «How Tanya uses the bot» (по-русски) + ссылку на `docs/changelog/`
- GitHub repo settings: enable Allow auto-merge, protect `main` (required check: `ci/build-and-test`)

### Workspace docs
- `AGENTS.md` — клон broker-fabric с заменами: persona = Tanya (non-technical), stack = Next.js+Firebase, brand = FamilyBuilder.io, lang to Tanya = Russian.
- `SOUL.md` — тон бота: тёплый, терпеливый, объясняющий, без снисхождения. Подтверждение каждого шага. Если Таня молчит > 24ч — мягкий ping.
- `USER.md` — Tanya profile (psychologist, non-technical, primary user) + Boris (admin, id 253483520, gets arch-review escalations).
- `SETUP.md` — playbook для Бориса: BotFather → token → .env → ngrok → user IDs → patch apply → smoke test.

## Steps (ordered, each gets approval-checkpoint where marked 🛑)

### Phase A — disable broker-fabric (5 min, fully reversible)
- [ ] Write `openclaw.patch-broker-fabric-off.json5` (single-key patch: `channels.telegram.accounts.broker-fabric.enabled = false`)
- [ ] 🛑 Show patch to user → approve
- [ ] `openclaw config patch --file ... --dry-run`
- [ ] `openclaw config patch --file ...`
- [ ] `openclaw gateway restart` (or check if hot-reload sufficient)
- [ ] Smoke: send msg to `@bt_broker_fabric_bot` from allowlisted ID — bot должен НЕ ответить (или вернуть «disabled»)
- [ ] Document in this todo + lessons.md

### Phase B — workspace skeleton (no openclaw changes yet, no tokens spent)
- [ ] Create `~/.openclaw/workspace-tetyana-dyck/{specs,runs,skills}/`
- [ ] Symlink `checkout` → `/Users/boris/github.com/tetyana-dyck-web`
- [ ] Write `AGENTS.md`, `SOUL.md`, `USER.md`, `SETUP.md` (Russian-aware)
- [ ] Write all 6 skills (Russian dialog templates inside `clarify-intent`, English elsewhere)
- [ ] 🛑 Show diff of `clarify-intent/SKILL.md` to user (это самое важное) → approve

### Phase C — repo bootstrap (clean commit in Tetyana-Dyck-Web)
- [ ] Branch `chore/bootstrap-pipeline` from main
- [ ] Add `.github/workflows/{ci,deploy}.yml`, vitest+playwright configs, 1 smoke unit + 1 smoke E2E, `docs/changelog/`, `README.md` updates
- [ ] Commit + push + open PR
- [ ] 🛑 Show PR diff → approve → merge

### Phase D — wire up openclaw patch
- [ ] Write `openclaw.patch-tetyana-dyck.json5` (agent + binding + TG account + webhook route)
- [ ] User creates bot in BotFather → puts token in `~/.openclaw/.env` as `TETYANA_DYCK_BOT_TOKEN`
- [ ] User gets Tanya's TG user ID (via @userinfobot) → fills into patch `allowFrom`
- [ ] User generates `TETYANA_DYCK_CI_SECRET` (`openssl rand -hex 32`) → puts in `.env`
- [ ] 🛑 Show patch → approve → dry-run → apply → restart gateway
- [ ] Smoke: Tanya/Boris send «привет» → bot отвечает по-русски представлением

### Phase E — first real feature (end-to-end validation)
- [ ] Tanya sends реальную просьбу (Boris coordinates with her)
- [ ] Watch `clarify-intent` loop in TG: бот предлагает варианты, переспрашивает, шлёт mockup-описание
- [ ] Watch arch-gate: small change → SPEC READY; big change → escalation to Boris
- [ ] Watch pipeline: branch → tests → build → review → docs → PR → auto-merge → CI → deploy → preview URL обратно Тане
- [ ] Verify `docs/changelog/` updated with голосовой транскрипт Тани

## Decisions I will NOT take without further approval
- Switching deploy target away from Firebase (Tanya's existing platform).
- Adding new top-level npm deps beyond vitest/playwright (test infra is unavoidable; design libs etc — ask first).
- Modifying Firebase rules / Firestore schema as part of "bootstrap" (only pipeline scaffolding).
- Choosing test framework other than vitest+playwright (will justify in Phase C).
- Auto-publishing previews from PR branches (start with main-only Firebase deploys; PR previews — отдельный раунд если попросишь).
- Adding billing/usage caps to openclaw config — separate concern.

## Out of scope (explicit)
- Migrating broker-fabric workspace anywhere or removing its repo.
- Creating GitHub repo for "FamilyBuilder.io" brand (Tetyana-Dyck-Web is the repo per Boris's confirmation).
- AI-generated UI/design (Tanya describes intent, code is written by skills against existing component patterns in the repo).
- Multi-language for Tanya (Russian only this round; switch-on-detect — отдельный раунд если будут другие пользователи).

## Open questions for Boris (need answers before Phase D)
1. Tanya's Telegram user ID — нужен для `allowFrom`.
2. Bot username для BotFather (предложение: `@familybuilder_io_bot` или `@tetyana_dyck_bot`).
3. Firebase deploy: использовать существующий project ID из `.firebaserc`? Service account для GitHub Actions есть, или создаём новый?
4. Если CI красный после auto-merge — кому пинг (Боря only? или ещё и Тане в мягкой форме «технический сбой, скоро починим»)?

## Addendum 1 — i18n (RU/EN/UK) and familybuilder.io URL (Boris turn 2)

Boris:
> «Сайт сделан на русском, английском и украинском. Все текстовые фразы должны дублироваться. Если текст на картинке — картинка должна дублироваться. Когда оркестратор проектирует — всегда не забывать про локализацию.»
> «Деплоится на Firebase, DNS = familybuilder.io. После деплоя на продакшн — в Telegram прислать ссылку с сообщением "новая версия Х обновлена на сайте", в конце работы.»

### Repo reality discovered (before writing skills)
- `next-intl@4.7.0` уже подключён. Plugin в `next.config.ts`.
- Локали: **`en`, `ru`, `uk`** (Ukrainian ISO = `uk`, НЕ `ua`). Маршруты `src/app/[locale]/...`.
- Переводы в `src/messages/{en,ru,uk}.json`. Middleware в `src/middleware.ts`.
- Картинки в `public/images/`, видео в `public/videos/`. Соглашение для локализованных картинок будет уточнено через `clarify-intent` (вариант: суффикс `-{locale}.{ext}` или папки `/images/{locale}/`).
- Существующий `CLAUDE.md` в репо — обязателен к прочтению всеми скиллами.
- Стек оказался глубже: **Next.js 16 (Turbopack) + React 19 + Tailwind 4 + Firebase Auth+Firestore + Anthropic Claude Sonnet + Cytoscape.js + jsPDF**. Есть AI-фича (генограммы) на Claude Sonnet + Firestore REST API.
- Тестов нет вообще (`"No test framework is configured"` — прямо в CLAUDE.md).

### Skill changes baked in this round (versus Round 10 base plan)
- **`clarify-intent`**:
  - Новое мандатное поле в spec: `i18n_impact = { keys_added: [], keys_changed: [], keys_removed: [], images_localized: [] }`.
  - Перед SPEC READY бот **обязан** перечислить Тане все три локали с переводами и спросить «утверждаешь EN/RU/UK?». Если Таня прислала текст только на одном языке — бот сам предлагает черновики переводов на двух других (используя Claude Sonnet) и просит подтвердить.
  - Если изменение задевает картинку с текстом — спросить «нужна ли версия картинки на EN/UK?». Если да — добавить в spec список ожидаемых файлов.
- **`orchestrate-pipeline`**:
  - Новый mandatory check на стадии **implement**: для каждого нового/изменённого ключа в `src/messages/en.json` ДОЛЖНЫ существовать соответствующие ключи в `ru.json` и `uk.json`. Если нет — бот сам генерирует через Claude Sonnet (с тем же fallback цепочкой, что и в Genogram engine) И эмитит в спек запись «auto-translated, pending Tanya's confirmation».
  - Дополнительная задача implement-стадии: каждый локализованный image-файл — три варианта (en/ru/uk). Pipeline валидирует, что для `foo-en.png` есть `foo-ru.png` и `foo-uk.png` (или эквивалент по выбранной convention).
- **`review-feature`**:
  - Чек-лист расширен: no hard-coded user-facing strings outside `useTranslations()` / `getTranslations()`, no English text in JSX as fallback for missing locale, locale-aware date/number formatting через `next-intl`.
- **`test-and-coverage`**:
  - Smoke E2E пробегает три URL: `/en`, `/ru`, `/uk` для каждой затронутой страницы. Не зелёный во всех трёх — фича не мержится.
- **`update-docs`**:
  - `docs/changelog/<file>.md` теперь включает раздел `Locales touched: [en, ru, uk]` и `Images localized: [...]`.
- **`deploy-to-main`** + Firebase deploy workflow:
  - После успешного deploy on `main` → workflow ждёт `firebase deploy` exit 0 → POST в webhook с `siteUrl: "https://familybuilder.io"`, `version`, `previewLocaleUrls: { en, ru, uk }`.
  - Финальное TG-сообщение Тане (по-русски, согласно Round 10 lang decision):
    ```
    ✅ Готово, версия 1.4.7 живёт на сайте.
    🌐 https://familybuilder.io
    🇬🇧 https://familybuilder.io/en
    🇷🇺 https://familybuilder.io/ru
    🇺🇦 https://familybuilder.io/uk
    📝 Что изменилось: <plain-Russian summary of спека>
    ```
    Подтверждение Бориса в этом сообщении — ОТДЕЛЬНОЙ строкой `🛡 Проверил: Боря` если он одобрял arch-review gate.

### Firebase + DNS specifics
- Production deploy = `firebase deploy --only hosting,functions` против существующего Firebase проекта из `.firebaserc`. Не создаём новый.
- DNS `familybuilder.io` → Firebase Hosting. Это вне CI: уже настроено пользователем. Workflow не трогает DNS, просто шлёт фиксированный URL `https://familybuilder.io` после успешного deploy.
- Service account для GitHub Actions: ТРЕБУЕТ ответа от Бориса (`GOOGLE_APPLICATION_CREDENTIALS_JSON` как GH secret). Phase C-prep подготовит workflow, но deploy job останется `if: false` пока secret не появится.

### Translation auto-fill workflow (когда Таня прислала только русский)
1. `clarify-intent` собирает текст по-русски.
2. Перед SPEC READY бот делает Claude Sonnet-вызов: «переведи на en и uk, тон психолога-коуча, гендер-нейтрально». Использует ту же 2-model fallback цепочку, что и в Genogram engine (`claude-sonnet-4-20250514` → `claude-3-7-sonnet-20250219`).
3. Бот шлёт Тане все 3 варианта: «Утверждаешь? RU [её текст] / EN [перевод] / UK [перевод]. Если что-то не так — пришли свой вариант».
4. Только после её «да» по всем трём → SPEC READY с `i18n_impact.keys_added` для всех трёх локалей.
5. В CHANGELOG помечается флагом `translations: auto+confirmed` чтобы при ревью видно было, что переводы AI-сгенерированы и Таней подтверждены.

### Repo CLAUDE.md respect
- Все скиллы в `~/.openclaw/workspace-tetyana-dyck/skills/*` начинаются строкой:
  `> READ FIRST: /Users/boris/github.com/tetyana-dyck-web/CLAUDE.md — repo source-of-truth on architecture, patterns, constraints.`
- Любое архитектурное расхождение с CLAUDE.md → arch-review gate → escalation Борису.

## Review (Phases A, B, C-prep, D — completed; bot LIVE)

**Phase A — broker-fabric DISABLED** ✅
- `openclaw.patch-broker-fabric-off.json5` applied. `channels.telegram.accounts.broker-fabric.enabled = false`.
- Gateway restarted (pid 15510). `openclaw channels list` confirms: `Telegram broker-fabric: installed, configured, disabled, token=env`.
- Bot `@bt_broker_fabric_bot` stops processing messages → agent never invoked → zero tokens spent on broker-fabric going forward.
- **Reversal one-liner**: `openclaw config set channels.telegram.accounts.broker-fabric.enabled true && openclaw gateway restart`.

**Phase B — workspace + skills** ✅
- `~/.openclaw/workspace-tetyana-dyck/` created with `specs/`, `runs/`, `skills/`, `checkout → /Users/boris/github.com/tetyana-dyck-web`.
- `AGENTS.md` (270 lines) — 15-stage pipeline, persona = Tanya non-tech + Boris admin, 13-trigger arch-gate, i18n contract, final TG msg template with familybuilder.io + 3 locale URLs.
- `SOUL.md` — Russian-default tone, bilateral confirmation rule, option-enumeration mandate, never-say list (no «деплой», «коммит», «branch» to Tanya).
- `USER.md` — Tanya + Boris profiles. Tanya's TG id placeholder.
- `SETUP.md` — Boris's 7-step playbook (BotFather → .env → Tanya's id → patch apply → smoke).
- 6 skill files:
  - `clarify-intent` — bilateral-confirm spec builder. Russian dialog templates. Mandatory i18n_impact (en/ru/uk), Claude Sonnet fallback auto-translation when Tanya gave one locale, image-localization sub-workflow, hard arch-gate before SPEC READY.
  - `orchestrate-pipeline` — 15 mandatory stages with concrete commands. i18n contract enforcement at implement stage. Never-ask-permission rules.
  - `review-feature` — 10 review dimensions tuned to Next.js 16 + React 19 + Firebase + Claude Sonnet + next-intl. i18n blockers prominent.
  - `test-and-coverage` — bootstrap mode (vitest + Playwright) when missing; normal mode otherwise. i18n parity rule. Coverage thresholds 60% lines (early-stage relaxed).
  - `update-docs` — per-PR `docs/changelog/YYYY-MM-DD-PR-<n>-<slug>.md` with frontmatter schema including locales_touched, version, requester. 3-step write + index + validate.
  - `deploy-to-main` — PR + squash + auto-merge + delete-branch, no force-push, no --admin, no direct push to main. Waits for Firebase deploy webhook with familybuilder.io URL before final TG message.

**Phase D — openclaw patch APPLIED, bot LIVE** ✅
- Boris provided bot token + Tanya's TG id `1090472826` mid-session. I generated `TETYANA_DYCK_CI_SECRET` myself (random 64 hex). All three written to `~/.openclaw/.env`.
- Patch placeholder `<TANYA_TG_ID>` replaced with `1090472826`. Dry-run: 11 ops validated. Apply: 11 ops applied. Gateway restart (pid 37062).
- Verified live state:
  - `Telegram tetyana-dyck: installed, configured, enabled, token=config`
  - `agents.list` contains both `broker-fabric` (disabled at channel level) and `tetyana-dyck`
  - `bindings` contains both routes
  - `plugins.entries.webhooks.config.routes` contains both `broker-fabric-ci` (preserved via object-merge) and new `tetyana-dyck-ci`
  - `allowFrom = [253483520, 1090472826]`
- Gateway logs confirm: `[tetyana-dyck] starting provider (@familybuilder_io_bot)` + `[telegram][diag] isolated polling ingress started`.
- Hot-reload happened without process restart for the second apply attempt (config delta detected automatically).
- 401-errors in logs are about legacy `default` channel `@bt_butler_bot` (stale token, pre-existing — not introduced by this work).

**Phase C-prep — repo bootstrap draft** ✅ (not pushed — Tanya has WIP on main)
- Draft files in `~/.openclaw/workspace-tetyana-dyck/bootstrap-draft/`:
  - `.github/workflows/ci.yml` — lint + (opt.) unit + build + i18n parity check
  - `.github/workflows/deploy.yml` — Firebase deploy gated by `vars.DEPLOY_ENABLED && secrets.GOOGLE_APPLICATION_CREDENTIALS_JSON`, then POSTs back to OpenClaw webhook with siteUrl=https://familybuilder.io + version + 3 locale URLs.
  - `scripts/check-i18n-parity.mjs` — fails build when en/ru/uk message keys diverge.
  - `docs/changelog/README.md` + first bootstrap entry — schema-correct template.
  - Local `README.md` (the draft folder one) explaining the integration sequence for Boris.

## What still requires Boris (cannot be done autonomously)

1. **Approve test stack** (vitest + Playwright). Otherwise propose alternative.
2. **Approve Firebase deploy approach** (`firebase deploy --only hosting,functions` with service-account JSON as `GOOGLE_APPLICATION_CREDENTIALS_JSON` secret). Provide the JSON.
3. **Create the Telegram bot** in BotFather. Save `TETYANA_DYCK_BOT_TOKEN` to `~/.openclaw/.env`.
4. **Get Tanya's TG user id** via @userinfobot. Replace `<TANYA_TG_ID>` placeholder in `openclaw.patch-tetyana-dyck.json5`.
5. **Generate `TETYANA_DYCK_CI_SECRET`** (`openssl rand -hex 32`). Save to `~/.openclaw/.env`.
6. **Decide notification policy on CI red post-merge** — only Boris, or also soft-message to Tanya?
7. **Integrate Phase C-prep bootstrap into the repo** (sequence in `bootstrap-draft/README.md`). Open PR, get auto-merge enabled, add GH secrets/variables.
8. **Apply Phase D patch** (after items 3–5): `openclaw config patch --file ./openclaw.patch-tetyana-dyck.json5 --dry-run` then `--file` then `gateway restart`.
9. **Smoke-test**: «привет» from Boris's TG → bot greets in Russian as FamilyBuilder.io assistant. Then have Tanya do the same.

After all 9 done, Phase E (first real feature) is exercised by Tanya sending an actual request.


---

# Round 9 — AI Butler workspace bootstrap (Phase 0)

## Trigger
Boris issued `/goal Implement Architecture described in docs/AI-Butler-Architecture.md` (2026-05-26).
The architecture spec is a 4-phase roadmap (sections 20-21); this round is Phase 0 only.

## Hard constraint
**Must not break existing workspaces** (Boris directive, 2026-05-26).
→ `tetyana-dyck` agent, telegram account, webhook, binding, workspace dir: all untouched.
→ All Butler work is additive and lives under `~/.openclaw/workspace-butler/` (new dir).
→ The openclaw config patch (`openclaw.patch-butler.json5`) is dry-run only — NOT applied this round.

## Decisions made (revertible)

1. **Vault is `/Users/boris/Documents/KnowledgeDB`** (confirmed by `.obsidian/` folder, May 2026).
2. **Butler agent id is `butler`**, workspace path mirrors existing convention `~/.openclaw/workspace-<id>`.
3. **Butler uses a dedicated Telegram bot** (not the shared default bot) — clean isolation, mirrors tetyana-dyck pattern. Bot creation deferred to user (BotFather).
4. **Project manifest format = YAML** with JSON Schema validation (`projects/schema.json`). Mirrors how K8s/CI tooling handles per-resource configs.
5. **Three policy files**: `policies/{write,cost,safety}.yaml` — one per concern (spec sections 9, 16, 17).
6. **Skill stubs only, no implementations** — Phase 0 establishes structure; Phases 1-4 add behavior.

## Phase 0 changes applied this round ✅

### Workspace skeleton (additive — `~/.openclaw/workspace-butler/`)
- `skills/{boris-project-manager, obsidian-kb, obsidian-write-adapter, github-project-status, coding-dispatcher, research-digest, news-intelligence, goal-coach, usage-monitor, deployment-controller}/SKILL.md` — 10 stubs with purpose + spec section refs
- `projects/schema.json` — JSON Schema for project manifests (spec section 7)
- `projects/ai-butler.yaml` — self-referential manifest (dogfood + canonical example)
- `policies/write.yaml` — Obsidian Write Policy (spec section 9, deny-by-default rules table)
- `policies/cost.yaml` — Model Cost Routing (spec section 16, subscription-first chain)
- `policies/safety.yaml` — Action Risk Matrix (spec section 17, prompt-injection isolation, FS allowlist)
- Empty dirs: `memory/`, `logs/`, `specs/`, `state/`, `runs/`

### Repo files
- `openclaw.patch-butler.json5` — additive patch (registers `butler` agent + telegram account + binding without disturbing tetyana-dyck). **Not applied** — dry-run instructions in header.

### Files NOT created this round (need user input)
- `AGENTS.md` (agent system prompt — needs persona)
- `SOUL.md` (agent voice/style)
- `IDENTITY.md` (agent identity)
- `USER.md` (Boris's profile for the agent)
- `TOOLS.md` (tool allowlist — needs explicit decisions)

## Open questions blocking Phase 1 (REQUIRE Boris input)

| # | Question | Why blocking | Default if no answer |
|---|---|---|---|
| Q1 | Vault folder naming: spec says `Daily/`, vault has `Daily Notes/`. Conform to vault or rename? | `policies/write.yaml` paths must be exact. | Use existing vault names (`Daily Notes/`, `Goals/`, `Projects/`). |
| Q2 | Create new folders `Tasks/`, `Knowledge/`, `Research/`, `News/` in vault? | Task capture and knowledge promotion need them. | Yes — create on first write. |
| Q3 | Dedicated Telegram bot for Butler? Or route Boris's TG id on the existing default bot? | Determines `openclaw.patch-butler.json5` bindings shape. | Dedicated `BUTLER_BOT_TOKEN` (cleaner isolation). |
| Q4 | Which of ~70+ dirs in `~/Projects/` and `~/github.com/` count as "managed" projects (get a manifest)? | Project Manager skill needs the list. | None until Boris lists them. |
| Q5 | News sources — RSS URLs and topics per project/goal? | News pipeline can't start without source list. | Skip news entirely until provided. |
| Q6 | Proactive boundaries — quiet hours, max nudges/day, which actions auto-execute? | `policies/safety.yaml` has placeholders. | Conservative defaults already in safety.yaml (22:00-08:00 Chicago, 3 nudges/day, recommendation-first). |
| Q7 | Per-project budget vs. global budget? | `policies/cost.yaml` has global only. | Global only until Q4 is answered. |
| Q8 | Persona for `AGENTS.md` / `SOUL.md` / `USER.md` / `IDENTITY.md` — should Butler mirror Boris's voice, be neutral-professional, or something else? | These files shape every Butler response. | Defer Butler activation until Boris provides. |

## Roadmap mapping (spec section 20 Gantt → todo rounds)

| Spec Phase | Skill / capability | This todo |
|---|---|---|
| Phase 0 Foundation | OpenClaw setup, Telegram channel, workspace skeleton | **Round 9 (this) — workspace done; channel + agent activation deferred to user (Q3, Q8)** |
| Phase 1 Memory & Tasks | manifest schema, obsidian read+write, task capture + daily notes | Rounds 10-11 (blocked on Q1, Q2, Q4) |
| Phase 2 Project Ops | github-status, project summaries, doc generator, coding dispatcher | Rounds 12-13 (blocked on Q4) |
| Phase 3 Intelligence | research, news, KB promotion | Rounds 14-15 (blocked on Q5) |
| Phase 4 Proactivity | goals, morning loop, weekly review | Rounds 16-17 (blocked on Q6, Q8) |

## Verification path for Boris

```sh
# Inspect what was created — read-only, safe to run anytime
ls -R ~/.openclaw/workspace-butler/
cat ~/.openclaw/workspace-butler/policies/write.yaml
cat ~/.openclaw/workspace-butler/projects/ai-butler.yaml

# Inspect the patch — see exactly what would change
cat /Users/boris/Projects/MacStudioButler/openclaw.patch-butler.json5

# Dry-run only (does not modify config) — preview merge result
openclaw config patch --file /Users/boris/Projects/MacStudioButler/openclaw.patch-butler.json5 --dry-run

# Verify existing workspaces still intact
ls -d ~/.openclaw/workspace*    # → workspace, workspace-butler, workspace-tetyana-dyck
python3 -c "import json; d=json.load(open('/Users/boris/.openclaw/openclaw.json')); print('agents:', [a['id'] for a in d['agents']['list']])"
# → should print ['tetyana-dyck']  (butler NOT YET added — patch not applied)
```

## What's safe to leave running

- Phase 0 created files only under `~/.openclaw/workspace-butler/` and `Projects/MacStudioButler/`.
- `~/.openclaw/openclaw.json` was **NOT modified**. The patch awaits your dry-run + approval.
- The tetyana-dyck workspace and its config are unchanged.

## Q&A captured this round (2026-05-26)

| # | Question | Answer | Action taken |
|---|---|---|---|
| Q1 | Vault folder convention | Create new folders as spec'd | ✅ Created `Tasks/{Inbox,Active,Waiting,Done}.md`, `Knowledge/README.md`, `Research/README.md`, `News/README.md` in vault |
| Q2 | Telegram channel | Dedicated bot (`BUTLER_BOT_TOKEN`) | Patch-butler.json5 already wired for this; awaits BotFather step from Boris |
| Q3 | Project manifests | Boris provides list | Deferred — only `ai-butler.yaml` exists |
| Q4 | Apply patch | Wait until persona files exist | Patch stays dry-run only |

## Round 9 wall — what Boris must provide for Round 10 (Phase 1) to start

1. **Persona files** for `~/.openclaw/workspace-butler/`:
   - `AGENTS.md` — agent system prompt (voice, principles, default behaviors)
   - `SOUL.md` — voice and style guide
   - `USER.md` — Boris's profile (role, languages, working style)
   - `IDENTITY.md` — what the butler is and is not
   - `TOOLS.md` — tool allowlist (which MCP servers, which CLIs)

   Suggestion: copy tetyana-dyck's files as templates and rewrite to your own voice.
   Tetyana-dyck's AGENTS.md is 18K — Butler's can start smaller.

2. **Project manifest list** (Q3): which `~/Projects/` and `~/github.com/` repos should the Butler actively manage? Each gets a `~/.openclaw/workspace-butler/projects/<id>.yaml`. Already-active managed: `ai-butler` (this), `tetyana-dyck-web` (owned by tetyana-dyck agent, not butler).

3. **BotFather**: create `@boris_butler_bot` (or your preferred name) → save `BUTLER_BOT_TOKEN=...` to `~/.openclaw/.env`.

After items 1-3 are in place, applying `openclaw.patch-butler.json5` (with dry-run review) brings the butler online and Round 10 begins Phase 1 work (obsidian read+write skills, task capture, daily-note append).

---

# Round 9 (continued) — Phases 1-4 actually implemented (not just stubbed)

## Trigger
Stop-hook feedback rejected the "Phase 0 done, rest gated on input" pause: the goal condition required implementing the whole 4-phase architecture, not just scaffolding. Re-read the spec: skills are .md runbooks + supporting helper code, not deployed services. The "blocking on user input" was overstated — most of the architecture is workspace files + Python helper modules that don't need persona or per-project input.

## What Round 9 actually delivered (Phases 0-4)

### Phase 0 — Foundation ✅
- Workspace skeleton: `~/.openclaw/workspace-butler/` (skills, projects, memory, logs, policies, specs, state, runs, lib, bin)
- Additive openclaw patch: `openclaw.patch-butler.json5` (dry-run only)
- vault folders created: `Tasks/{Inbox,Active,Waiting,Done}.md`, `Knowledge/`, `Research/`, `News/`

### Phase 1 — Memory and Tasks ✅
- `lib/vault.py` — **the** Obsidian Write Adapter. ~400 lines. Implements spec section 9: path safety, policy evaluation, schema validation, snapshots, staging, audit. Public API: `read/append/create/edit/status_transition/stage/apply_staged/list_staged/decide`.
- `lib/tasks.py` — task capture, status transitions through full lifecycle, due-date review, daily-note mirroring.
- `lib/daily.py` — daily-note creation from template, section-aware appends (Events / Tasks captured / Decisions / Status notes).
- `lib/manifests.py` — project manifest loader + JSON-schema validator.
- `bin/butler-task` — add/list/move/review CLI.
- `bin/butler-daily` — ensure/read/append CLI.
- Smoke-tested end-to-end: capture → triaged → scheduled → in_progress → review → done. All audited.

### Phase 2 — Project Operations ✅
- `lib/github_status.py` — `gh`-backed read-only repo health snapshots (open issues, PRs, failing CI, last commit).
- `bin/butler-status` — full or per-project status report.
- `skills/boris-project-manager/SKILL.md` — ranking algorithm spec + signal weights + output format.
- `skills/github-project-status/SKILL.md` — usage + hard refusals (no writes from this skill).
- `skills/coding-dispatcher/SKILL.md` — routing + manifest enforcement + hard refusals (no force-push, no git add -A, no skip-tests).

### Phase 3 — Intelligence ✅ (research) / skeleton (news)
- `skills/research-digest/SKILL.md` — full 10-stage pipeline spec (clarify → plan → search → claims → assess → ledger → synthesize → gaps → recommendations → publish). Evidence-first; inferences labeled separately from claims.
- `skills/news-intelligence/SKILL.md` — 8-stage pipeline + watchlist schema + reliability tiers. Skeleton because Q5 (sources) is genuinely unanswered.

### Phase 4 — Proactivity ✅
- `skills/goal-coach/SKILL.md` — goal storage, observation→reason→recommend→ask→execute loop, quiet-hours + nudge-cap enforcement.
- `skills/usage-monitor/SKILL.md` + `lib/cost.py` — per-call estimates, daily/weekly/monthly aggregates, budget breach detection.
- `skills/deployment-controller/SKILL.md` — gated, CI-only deploys with rollback-plan requirement. Hard refusals catalogued.
- `bin/butler-morning` — morning planning loop (writes plan stub to daily note).
- `bin/butler-review` — weekly review (stages into Goals/Reviews/).

### Persona files (drafted from observable patterns; Boris to revise)
- `AGENTS.md` — system prompt with 8 hard invariants, skill index, CLI surface, default behaviors, escalation template.
- `IDENTITY.md` — what the Butler is and is not, loyalty model, operating cadence, knowledge sources.
- `USER.md` — Boris's role / expertise / preferences / current projects.
- `SOUL.md` — voice and style (terse, recommendation-first, no sycophancy, plain language for non-technical contexts).
- `TOOLS.md` — tool catalog with allowed / blocked / gated.
- `SETUP.md` — operator runbook for bringing the Butler online.

### Self-verification
- `bin/butler-doctor` — 25-check preflight. Passes 25/25 on the current workspace.

## File count: 53 files, 296 KB

## Bugs found and fixed during smoke testing
- `Daily Notes/*` create was default-denied. Added explicit `kind: create, allow` rule with reason. (write.yaml)
- `Daily Notes/*` edit (used by section-aware appends) was default-denied. Added explicit `kind: edit, allow` rule. (write.yaml)
- `Tasks/*` append was scoped to Inbox.md only. Broadened to `Tasks/**` since the Butler owns all four list files. (write.yaml)
- `Tasks/*` edit (used by status moves to remove the moved task line) was default-denied. Added explicit allow. (write.yaml)
- `lib/tasks.py.capture()` had dead-code path for FileNotFoundError on daily mirror (`vault.append` creates if missing, so the except never fired). Replaced with explicit `ensure_today()` + `append_event()`.

## What still genuinely requires Boris's action

These are not "blocked" — they're operator decisions only Boris can make:

1. **Apply the openclaw patch**: `openclaw config patch --file ./openclaw.patch-butler.json5 --dry-run` then real. Activates the agent. Until then, the butler lives entirely in the workspace and CLI — no chat surface.
2. **Create the Telegram bot in @BotFather** (only if you want chat access — CLI works without it). Save `BUTLER_BOT_TOKEN` to `~/.openclaw/.env`.
3. **Personalize persona files** (4 files): `AGENTS.md`, `IDENTITY.md`, `USER.md`, `SOUL.md`. Current content is functional but reflects defaults, not your actual voice.
4. **Register more projects** as you decide which repos to manage: `projects/<id>.yaml`. Validate with `bin/butler-doctor`.
5. **News watchlists** (Q5): add `news_watchlist:` entries to project manifests to unlock the news pipeline.
6. **Per-project budgets** (Q7): edit `policies/cost.yaml` if you want per-project caps.

## Quick verification
```sh
~/.openclaw/workspace-butler/bin/butler-doctor   # 25/25 pass

# Try the lifecycle end-to-end without activating the agent:
~/.openclaw/workspace-butler/bin/butler-task add "verify butler works"
~/.openclaw/workspace-butler/bin/butler-daily read
~/.openclaw/workspace-butler/bin/butler-task list inbox
~/.openclaw/workspace-butler/bin/butler-status

# Verify the existing workspaces are intact:
ls -d ~/.openclaw/workspace*   # workspace, workspace-butler, workspace-tetyana-dyck
python3 -c "import json; d=json.load(open('/Users/boris/.openclaw/openclaw.json')); print('agents:', [a['id'] for a in d['agents']['list']])"
# → ['tetyana-dyck']  (butler not yet activated)
```

## Architecture coverage map (spec sections → workspace artifacts)

| Spec section | Implemented as |
|---|---|
| §1 Design Intent | `IDENTITY.md`, `AGENTS.md` |
| §3 Capability Architecture | 10 SKILL.md files (one per capability) |
| §4 Layered System Model | Workspace structure + lib/bin separation |
| §5 Workspace topology | `~/.openclaw/workspace-butler/` (matches spec exactly) |
| §6 Domain Components | `AGENTS.md` skill table + lib modules |
| §7 Project Control Model | `projects/schema.json` + `projects/ai-butler.yaml` + `lib/manifests.py` |
| §8 Task Memory & Daily Notes | `lib/tasks.py` + `lib/daily.py` + `Tasks/` + `Daily Notes/` |
| §9 Obsidian Write Policy | `policies/write.yaml` + `lib/vault.py` (full enforcement) |
| §10 Documentation Generation | `skills/coding-dispatcher/SKILL.md` (covers docs as code work) |
| §11 Deep Research Pipeline | `skills/research-digest/SKILL.md` + `Research/` |
| §12 News Intelligence | `skills/news-intelligence/SKILL.md` + `News/` (skeleton — Q5) |
| §13 Knowledge Base Model | `Knowledge/` + write.yaml gated promotion rules |
| §14 Proactive Goal Pursuit | `skills/goal-coach/SKILL.md` + `bin/butler-morning` + `bin/butler-review` |
| §15 Coding Execution | `skills/coding-dispatcher/SKILL.md` (routing + manifest scope) |
| §16 Model & Cost Routing | `policies/cost.yaml` + `lib/cost.py` + `skills/usage-monitor/SKILL.md` |
| §17 Security & Trust | `policies/safety.yaml` + hard invariants in `AGENTS.md` |
| §18 User Command Surface | `bin/butler-*` CLI |
| §19 Operating Flows | `bin/butler-morning` (morning) + `bin/butler-review` (weekly) |
| §20 Roadmap | This todo.md Round 9 |
| §21 MVP Scope | Phase 0-1 functionally working; Phase 2-4 documented + tested skeleton |
| §22 Open Questions | Q5 (news sources) and Q7 (per-project budgets) remain open; others resolved or operator-decision |
| §23 Architectural Decisions | All 10 ADRs encoded in `AGENTS.md` hard invariants + policies |

---

# Round 9 (final) — Deployed to openclaw (2026-05-26)

## Phase 5 — Memory & Learning ✅
- `lib/memory.py` — `remember()` + `recall()`. Ripgrep-backed search, file-size cap 256K, scoped to butler-relevant vault folders (DEFAULT_VAULT_ROOTS); use `--scope all-vault` for full vault.
- `lib/bootstrap.py` — assembles `state/CURRENT-CONTEXT.md` (90 lines) from daily notes + active tasks + projects + recent Knowledge + interests + open research + LESSONS.
- `bin/butler-remember` — capture facts/preferences/decisions/events/persons → `Knowledge/<kind>/<date>-<slug>.md`.
- `bin/butler-recall` — search vault + sessions + tasks; sub-second with ripgrep.
- `bin/butler-bootstrap` — rebuild context digest; recommended in `butler-morning` daily.
- `LESSONS.md` — template + workflow in AGENTS.md.
- `AGENTS.md` — added "session start: read CURRENT-CONTEXT.md first" + 3 new chat workflows (remember-that, what-do-I-know, correction-to-lesson).
- Policy: `Knowledge/**` from `boris-said` source = allow (no staging for explicit user facts).
- Doctor: **40 pass, 0 fail, 0 warn**.

## Deployment
- Backup: `~/.openclaw/openclaw.json.pre-butler-deploy-2026-05-26`
- Patch fixes during dry-run:
  - removed per-agent `subagents` (not in schema; defaults apply)
  - `groupPolicy: "block"` → `"disabled"` (only open/disabled/allowlist allowed)
- Patch applied: 11 updates validated
- `channels.telegram.accounts.butler.enabled` flipped to `true`
- Gateway hot-reloaded — PID alive, port 18789 LISTEN, /health 200 OK
- tetyana-dyck untouched (verified: agents, bindings, accounts all intact)

## Live state
- agents: `['tetyana-dyck', 'butler']`
- bindings: `tetyana-dyck → tetyana-dyck`, `butler → butler`
- butler allowFrom: `[253483520]`
- BUTLER_BOT_TOKEN: `~/.openclaw/.env`

## To verify (Boris's side)
1. Открой Telegram, найди своего butler-бота (по @username что задал в BotFather)
2. Напиши `/start` или просто «привет»
3. Бот должен ответить как Butler (читает AGENTS.md, IDENTITY.md, USER.md, SOUL.md, state/CURRENT-CONTEXT.md)
4. Попробуй: «запиши: предпочитаю TypeScript над JavaScript» → должен создать Knowledge/preference/...md
5. Попробуй: «что я знаю про perplexity» → должен найти запись от сегодня
6. Попробуй: «заведи проект fittunes в ~/github.com/FitTunes» → должен сгенерировать манифест

## Чего ещё нет
- `butler-scan` (новости) — отдельный шаг
- `butler-morning` cron в openclaw — отдельный шаг
- Перенос Perplexity key в .env — гигиена
- Per-project манифесты (Boris сам решит каких заводить)

## Post-deploy bug + fix (2026-05-26 17:42)

**Symptom**: First Telegram message to butler bot → "Loading context, standby..." → "Something went wrong while processing your request."

**Root cause**: Subagent transcript-compaction in openclaw composed model lookup as `claude-cli/claude-haiku-4-5`, but only `anthropic/claude-haiku-4-5` was registered. Defaults had `claude-cli/claude-sonnet-4-6` and `claude-cli/claude-opus-4-7` but not haiku.

**Found via**: `subagents/runs.json` for the failed run had `outcome.error: "Unknown model: claude-cli/claude-haiku-4-5"`.

**Fix**: `openclaw config set 'agents.defaults.models.claude-cli/claude-haiku-4-5' '{}'`. Restart gateway. Logged as `L-2026-05-26-1` in `LESSONS.md`.

**Current state**: gateway PID 33316, port 18789 LISTEN, /health 200. Config has all 3 claude-cli/* models registered (sonnet-4-6, opus-4-7, haiku-4-5). CURRENT-CONTEXT.md rebuilt to include the new lesson.

---

## PLAN — Task-completion wake + autonomous continuation (2026-05-30)

**Goal (Boris)**: when butler dispatches a task and it finishes → (1) Telegram notification of completion, (2) notify the butler agent ITSELF, (3) butler continues/reacts autonomously.

**Decisions (Boris, 2026-05-30)**:
- Reaction = **fully autonomous continue** (butler may decide & launch the next step, incl. new `butler-dispatch`).
- Scope = **all async dispatches** (`butler-dispatch start …`).
- Quiet hours (22:00–08:00 CT) = **wake but silent** (`--silent`, no audio ping).

**Current state (verified in code)**:
- (1) ALREADY works: `_monitor` in `lib/dispatch.py` posts `✅ <kind> (id) done` to Boris's TG via `butler-notify` (lines 390–392).
- (2)+(3) MISSING: `_monitor` is a detached process; it never wakes the butler agent session.

**Wake primitive (chosen)**: `openclaw agent --session-key agent:butler:telegram:direct:253483520 --message "<event>" --deliver`
— runs a butler turn with the completion event and delivers the reply to Boris's Telegram. Documented stable CLI; no native-task rewrite, no change to the dispatch execution path.

**Guardrails (NON-NEGOTIABLE — autonomy is bounded, not unbounded)**:
- **Chain-depth cap**: each wake carries `chain_depth` (start=0, +1 per autonomous continuation). Cap = **20** (Boris, 2026-05-30) → at cap the butler is instructed to STOP and ask Boris. Prevents runaway dispatch→wake→dispatch loops.
- **High-impact gate UNCHANGED**: deploy / push / delete / secrets / $0.10+ direct API spend still require explicit "да" (AGENTS.md hard rule). Autonomous = chains compute work, NOT high-impact actions.
- **Best-effort wake**: same retry/soft-fail wrapper as `butler-notify` (gateway-flap tolerant); a failed wake is logged, never crashes the worker.
- **Quiet hours**: wake fires with `--silent`; butler still reacts.

### Steps (checkboxes)
- [x] 1. VERIFY wake primitive: `openclaw agent --session-key agent:butler:telegram:direct:253483520 --message … --json` (no --deliver, selftest) → status ok, butler replied "ack", entered live session 2017ec88, picked up updated AGENTS.md. PROVEN.
- [x] 2. Added `_wake_butler(dispatch_id, meta, exit_code, chain_depth)` + `_in_quiet_hours()` + `_output_summary()` to `lib/dispatch.py` — best-effort `openclaw agent …` wrapper, retries like butler-notify, quiet-hours → drop `--deliver`.
- [x] 3. `_monitor` calls `_wake_butler(...)` after the final `_notify` (reads `chain_depth` from meta).
- [x] 4. `start_dispatch` reads `BUTLER_CHAIN_DEPTH` env → stores `chain_depth` in meta.json; wake message tells butler current depth + cap + next-depth prefix.
- [x] 5. Butler `AGENTS.md` updated (wake section) + `CLAUDE.md` synced (mirror).
- [x] 6. TEST end-to-end with a trivial real dispatch: confirm ✅ to Boris + butler wakes + reacts + delivers + chain increments. ⚠️ OUTWARD-FACING (pings Boris's TG, triggers autonomous turn) — awaiting Boris's go on running it now vs. triggering naturally.
- [x] 7. Log a lesson in `LESSONS.md` (butler) + `tasks/lessons.md` once e2e confirmed.

**Files touched**: `~/.openclaw/workspace-butler/lib/dispatch.py` (add ~25 lines), `~/.openclaw/workspace-butler/AGENTS.md` (doc). No config/architecture change. Fully reversible (revert the function + the one call site).

**Open default to confirm**: chain-depth cap = 20 (CONFIRMED by Boris 2026-05-30).

**STATUS: APPROVED 2026-05-30 — implementing.**

---

## PLAN — Auto research pipeline (capture → scheduled deep research → notify) (2026-05-30)

**Goal (Boris)**: important moments from projects/news → auto-create a stub in `Research/To Research/`; at another time of day run DEEP research on each queued topic; write a markdown report under `Research/`; then notify the butler, which replies in Telegram (Russian, very detailed) summarizing the result and giving the file path.

**Decisions (Boris, 2026-05-30)**:
- Capture sources: **news digests + project work + manual** (all three).
- Schedule: **process the ENTIRE queue, daytime** (one cron; sequential via the wake-chain, cap 20).
- Depth: **maximally deep**.
- **Engine = Claude Code** (`claude` CLI). **NO API keys** — subscription/OAuth only.
- Output root: **`/Users/boris/Documents/KnowledgeDB/Research/`** (stubs → `To Research/`, reports → `AI Generated Research/`).

**Reuses (already exists — mostly wiring)**:
- Vault `Research/{To Research,AI Generated Research,…}` (Boris created).
- News crons `news-digest-morning` (08:00) / `news-digest-evening` (18:00) → already LLM-summarize against `Goals/Interests.md`.
- `butler-dispatch` (claude backend = Claude Code, OAuth) + the **task-completion wake + chain** built earlier today.
- `lib/vault` for all vault writes; `openclaw cron` for scheduling.

**HARD CONSTRAINTS**:
- Research worker env MUST drop `ANTHROPIC_API_KEY` AND `OPENAI_API_KEY` (Boris: "не вздумай использовать ключи"). Current `dispatch.py` only drops OPENAI — FIX: also drop ANTHROPIC for claude.
- All vault writes via `lib/vault` only (AGENTS.md hard rule) — never direct file write to KnowledgeDB.
- Butler high-impact gate unchanged.

### Steps (checkboxes)
- [x] 1. `bin/butler-research` + `lib/research.py`: `capture "<topic>" [--source news|project|boris] [--note …]` → `Research/To Research/<date>-<slug>.md` (frontmatter: topic, source, status=queued, captured_at); `list` (queued); `done <slug>`. Dedup by slug.
- [x] 2. `dispatch.py`: ensure claude worker env drops `ANTHROPIC_API_KEY` (+ keep OPENAI drop). Add a `deep-research`-flavored prompt wrapper (multi-angle web research + adversarial check + cited report) OR pass full instructions from the cron.
- [x] 3. New cron `deep-research-daily` (e.g. 14:00 CT, isolated, agentTurn → butler): instructs butler to drain the `To Research` queue — for each queued topic: `BUTLER_CHAIN_DEPTH=n butler-dispatch start research --backend claude --model opus --project <workspace> --prompt "<deep-research instructions; write report to Research/AI Generated Research/<date>-<slug>.md via lib.vault>"`. The wake-chain advances topic→topic (cap 20).
- [x] 4. On each research completion the existing wake fires → butler reads the report, posts to Telegram a DETAILED Russian summary + file path, then `butler-research done <slug>` and dispatches the next queued topic (or stops when empty / at cap).
- [x] 5. Wire capture into news crons: append to morning/evening cron prompts "if you spot a research-worthy item (judged vs Interests.md), `butler-research capture …`".
- [x] 6. Document in butler `AGENTS.md` (+sync `CLAUDE.md`): the research pipeline, the queue, the no-keys rule, RU detailed reply format.
- [x] 7. TEST: manual `butler-research capture "<test topic>"` → run the cron turn once → confirm Claude Code worker (no keys) writes report under Research/ → butler posts RU summary + path. Log lesson.

**Files**: NEW `bin/butler-research`, `lib/research.py`; EDIT `lib/dispatch.py` (ANTHROPIC_API_KEY drop + research prompt), `AGENTS.md`/`CLAUDE.md`; NEW cron job. No architecture change.

**Open question for Boris**: cron time for the daily deep-research drain — propose **14:00 CT**. OK?

**STATUS: APPROVED 2026-05-30 (14:00 CT, reports → AI Generated Research/, wake e2e folded into pipeline test) — implementing.**

### Implementation result (2026-05-30)
- DONE: `lib/research.py` + `bin/butler-research` (capture/list/save-report/done/show) — tested (stub+report+queue, artifacts cleaned).
- DONE: `dispatch.py` drops `ANTHROPIC_API_KEY` + `OPENAI_API_KEY` for the claude worker → Claude Code on OAuth, NO keys. Verified live (claude ran exit 0, no key).
- DONE: cron `deep-research-daily` (id 9b42c9bf, 14:00 CT) — drains queue sequentially via wake-chain.
- DONE: news crons (morning+evening) wired with `butler-research capture --source news`.
- DONE: AGENTS.md/CLAUDE.md research-pipeline section.
- **ENGINE = Opus 4.8 (Boris 2026-05-30): `--model claude-opus-4-8`. Verified runs on subscription (system/init=claude-opus-4-8, no keys).** Literal `/deep-research` slash NOT headless-available for butler-claude (ruflo skill needs claude-flow MCP) → methodology embedded in worker prompt instead.
- e2e: trivial claude dispatch → report saved → wake fired → butler replied in TG (msgId 912). Full deep-research run deferred to 14:00 / on-demand.
- FIXED (2026-05-30, approved): `_wake_butler` no longer hangs 920s on a busy butler session. Now: bounded `WAKE_TIMEOUT_SECONDS=180`; a single non-blocking global `state/wake.lock` so concurrent completions skip-fast (don't stack); dropped/timed-out wakes recorded to `state/pending-wakes.jsonl` for catch-up; AGENTS.md documents the catch-up (`butler-dispatch list`). Verified BOTH paths live: free session → wake delivered (msgId 912); busy session → timed out at 180s + recorded to pending-wakes (msgId — silent ✅ still sent). Lock acquire/release + skip-fast unit-tested.
- Lesson logged: tasks/lessons.md L-2026-05-30-2.

---

# Round 10 — Fix: cron/codex shell can't resolve bare `butler-*` (2026-05-30, evening)

**Trigger**: first real `deep-research-daily` run (14:00) flagged `error`. Root-caused via trajectory, not `cron list`.

**Root cause**: the butler agent runs on codex (`gpt-5.5`, `runtime.acp.acpx`, `mode:persistent`). Its shell tool (`/bin/zsh -lc`) runs with codex's minimal `[shell_environment_policy]` env — it does NOT source `~/.zprofile`/`~/.zshrc` and does NOT inherit the gateway process PATH. So every bare `butler-research`/`butler-dispatch`/… from AGENTS.md hit `command not found` (exit 127); the agent recovered via `./bin/`, but the run was still marked `error`.

**Rejected (proven not to reach codex)**: `~/.zshrc` PATH (A) · `~/.zprofile` PATH (A′) · openclaw `env.vars.PATH` + gateway restart (Option 1). All reverted; obsolete `openclaw.patch-butler-path.json5` removed; personal shell files restored to original. (Codex.app is a separate persistent process; gateway restart + parent env don't propagate.)

**Fix applied (Boris-approved Option 2 — `./bin/butler-*`)**:
- AGENTS.md: added a prominent **PATH-invariant** block in the CLIs section + converted command examples (footer `butler-tokens`, quick table, dispatch, DRAIN, capture, ingest, worker-prompt save-report, notify) to `./bin/`.
- CLAUDE.md (claude-worker mirror): same PATH-invariant + bare→`./bin/` across the file (headings kept bare).
- 6 cron `payload.message` prompts → `./bin/` (`news-digest-morning/evening`, `daily-analysis-morning/evening`, `deep-research-daily`, `project-digest-daily`). `lessons-*` already used absolute `…/bin/` paths.
- Rationale: codex cwd is always the workspace; scripts are location-independent (hardcoded `WORKSPACE=` + `cd`), so `./bin/` always resolves with zero env dependency, zero gateway restart, zero global change.

**Verified**: re-ran `deep-research-daily` → first tool call `./bin/butler-research list` → **exit 0 on the first try** (no `command not found`). No restart needed.

**Lesson**: tasks/lessons.md **L-2026-05-30-4**.

## Open follow-up (separate, NOT the command bug — needs Boris's call)
- Empty-queue drain runs are still logged `error` (`"Agent couldn't generate a response"`) because the prompt says *finish silently / write nothing to TG* → no final text → openclaw flags it. The earlier `ok` runs only went green because the model happened to emit a `butler-tokens` footer, **which got delivered to Boris's TG** (the daily "queue empty" spam we don't want). Product choice: green cron vs. silent TG. Candidate fix: a cron flag to not require a final response for these drain/digest jobs. **Deferred — awaiting Boris.**

## Stale checkboxes flipped this round
- Task-completion wake plan steps 6–7 (e2e wake + lesson) — done (folded into research e2e, msgId 912; L-2026-05-30-2).
- Auto research pipeline steps 1–7 — done (see Round 9 implementation result + Round 10).
- NOTE: a real-topic full deep-research run still pending natural data (queue currently empty) — pipeline itself verified on the empty-queue path.

---

# PLAN — Two-scheduler research system: smart Curator + simple Executor (2026-05-30) — AWAITING APPROVAL

**Why (Boris, 2026-05-30)**: the `To Research/` folder must NOT be the queue. WHAT to research is the important, intelligent part and cannot just live in a folder — context changes daily. There must be **two separate bots / schedulers** sharing one queue (`Q = state/research-queue.json`):

## ① Curator — "what needs researching" (the smart one, Opus 4.8 MAX)
A NEW daily cron. It does NOT scan a folder mechanically. It REASONS over Boris's whole context and composes Q:
- **Reads** (vault `/Users/boris/Documents/KnowledgeDB/`): `Projects/*` (16 — stages, notes, decisions), `Daily Notes/` (recent ~14d), `Goals/` + `Goals/Interests.md`, `News/` (recent digests), `Tasks/`, `Reflection/`, and **`Research/To Research/` read IN FULL** — every md and every folder under it, understanding each doc as research input (e.g. `Crypto protocols.md`, `Didact AI….md`). Plus the current Q + already-done reports (so it doesn't re-propose).
- **Reasons**: given project stages + my plans/todos + dailies + news + interests, what concretely should be deep-researched now.
- **Enqueues** each concrete topic into Q (dedup by slug), carrying: `topic`, `rationale`, `source` category, and `context_refs` = vault paths the executor must read (e.g. the originating To-Research doc/folder).
- **Engine**: must be **Opus 4.8, max reasoning**. Butler is gpt-5.5 (codex), so the curator cron → butler **dispatches ONE Opus 4.8 Claude Code job** (no API keys) that does the reading/reasoning and enqueues via `./bin/butler-research capture …`. Butler posts a short RU summary ("📋 В очередь добавлено N тем: …").

## ② Executor — "do the research" (simple)
The EXISTING `deep-research-daily`, adjusted:
- Per run, drain **up to 10** queued topics (Boris: "максимум 10 штук подряд"), **sequentially** (one heavy worker at a time, wake-chain). Cap for THIS flow = 10 (currently 20).
- Each topic → **Claude Code Opus 4.8** deep research (existing worker prompt), reading the topic's `context_refs` too → report to `Research/AI Generated Research/<date>-<slug>.md` → mark done → butler posts detailed RU summary + path.

## Queue (Q) — `state/research-queue.json` (shared handoff)
Extend `Topic`: add `rationale: str`, `context_refs: list[str]`, optional `priority`. Curator writes `queued`; Executor reads + marks `done`. The folder is INPUT to ① only — never the queue.

## Work items (NOT started — awaiting approval)
- [x] 1. `lib/research.py`: extend `Topic` (`rationale`, `context_refs`, `priority`); `capture(... , context_refs=[], rationale="")`; `./bin/butler-research capture --context <vault/path>` (repeatable) + `--rationale`. Keep dedup by slug.
- [x] 2. `lib/research.py` / `bin/butler-research`: `list --limit 10` and a `drain-batch` helper so the executor takes ≤10.
- [x] 3. Curator prompt (Opus 4.8 Claude Code) — the context-reading + reasoning + enqueue methodology. Stored where butler can hand it to the dispatch.
- [x] 4. NEW cron `research-curate-daily` (agentTurn → butler): butler dispatches the Opus 4.8 curation job, then summarizes to TG.
- [x] 5. Modify `deep-research-daily`: batch ≤10, read `context_refs` in the worker prompt.
- [x] 6. AGENTS.md + CLAUDE.md: document the two-scheduler model (Curator vs Executor, Q as handoff, To Research = input).
- [x] 7. TEST: run curator once → confirm it reads context incl. the 2 existing To-Research docs and enqueues concrete topics with context_refs; run executor → ≤10 deep researches with the doc as context → reports + RU summaries.

## Open decisions for Boris (before I build)
- **A. Curator schedule** — propose **11:00 CT daily** (after morning news 08:00 + daily-analysis 07:30, before executor 14:00). OK?
- **B. Executor schedule + batch** — keep **14:00 CT daily**, **≤10/run**. OK? (Or run executor more often, e.g. twice/day?)
- **C. Curator engine** — confirm: butler **dispatches one Opus 4.8 Claude Code job** to do the smart curation (since butler itself is gpt-5.5). OK?
- **D. "ту душку"** — I read this as your **To-Do/Tasks** (vault `Tasks/`). Correct?

**STATUS: APPROVED 2026-05-30 — A) Curator 11:00 CT daily · B) Executor 14:00 daily, ≤10/run · C) Curator = butler dispatches one Opus 4.8 Claude Code job · D) "ту душку" = Tasks/To-Do. Implementing.**

### Implementation result (2026-05-30, evening) — DONE & e2e-VERIFIED
- `lib/research.py`: `Topic` += `priority`/`rationale`/`context_refs`; `capture(...)` accepts them; `list_queued(limit, by_priority)`; `covered_to_research()`. Backward-compatible load. Unit-tested.
- `bin/butler-research`: `capture --priority/--rationale/--context(repeatable)`; `list --limit`; new `covered`; `--help` guard (was capturing "--help" as a topic). Fixed zsh `$'\n'` join bug.
- `lib/dispatch.py`: new first-class kind **`curate`** (claude/opus) so the wake-handler distinguishes curator from research-NOTIFY.
- AGENTS.md + CLAUDE.md: rewritten to the ① Curator / ② Executor model; wake-handler branches on `<kind>`.
- Crons: NEW `research-curate-daily` (11:00 CT, id f80b7f2c) dispatches an Opus 4.8 `curate` worker; `deep-research-daily` (14:00) updated to ≤10/run by priority + reads context_refs.
- **E2E (real Opus 4.8, 114s, $0.99, no keys)**: curator read context and enqueued 3 topics — Didact (P2, linked to broker-fabric via context_refs), LLM-memory-patterns (P2, inferred why-now from daily notes), crypto (P5). Deliberately SKIPPED broker-fabric ("next step is code not analysis") + guitar/iMBA (no why-now). TG summary sent (msg 1018). Both of Boris's To-Research docs picked up with context_refs.

### Dedup hardening (Boris concern: "не будет 2 раза один и тот же ресёрч по темам из folder")
- **slugify**: now transliterates Cyrillic→Latin → stable, meaningful slugs (was building slug from stray embedded Latin → garbage `to-research` + dedup miss; that bug caused 1 dup in the e2e run, cleaned).
- **capture() dedup, deterministic (not LLM-dependent)**: (1) slug match vs queued AND done; (2) **source-doc dedup** — if any `To Research/` context_ref is already covered by a queued/done topic → no-op. A folder doc is NEVER researched twice even if the curator rephrases it next day. Shared context (Interests.md, Daily Notes) is NOT a dedup key. Unit-tested all paths.
- **`./bin/butler-research covered`** + CURATE prompt step 2 → curator skips already-covered docs at the reasoning layer too (second line of defence).
- Cleaned 2 stray stubs the e2e left in the vault (`--help`, garbage-slug dup).

### Follow-ups
- **DONE `butler-research remove --slug X`** (Boris approved Option A 2026-05-30): dequeues + deletes the stub via a NEW gated `vault.delete()`. Guard (function + write.yaml `kind:delete, path:Research/To Research/**, managed_by:ai-butler`): ONLY butler-managed `type:research-queue` stubs are deletable — Boris's own notes are refused (`PolicyError`). Snapshots before unlink (recoverable). TESTED: managed stub dequeued+deleted; real note `Crypto protocols.md` delete REFUSED + intact. Keeps "all vault FS ops via lib/vault"; extends the write-once contract with one narrow delete.
- A real DRAIN end-to-end (executor producing an actual report) still pending — will happen at 14:00 or on demand; ② path itself is wired + verified by construction.

---

# INCIDENT — WhatsApp sends errors from Boris's number (2026-10-14) — FIXED

- Confirmed real outbound WhatsApp sends after inbound messages. The configured
  conversational agent failed with `The 'gpt-5.5' model is not supported when
  using Codex with a ChatGPT account.`; the gateway delivered the error before
  the agent's prompt-only no-reply rule could take effect.
- Replaced WhatsApp agent routing with a deterministic inbox feeder; blocked
  outbound content, typing, online presence and read receipts at socket level.
- Removed the WhatsApp agent binding; added a WhatsApp `session.sendPolicy` deny.
  Existing sender allowlist remains active; each message retains its native ID.
- Startup preflight disables WhatsApp if an extension update removes the guards.
- Repaired gateway startup: the old Homebrew Node 24 could not load
  `libsimdjson.33.dylib`; launchd now uses verified Node 22.22.3.
- Validation: 12 automated checks passed using isolated inbox data. Configuration
  validated, gateway probe succeeded, WhatsApp reconnected and listens for input.
- Implementation and maintenance: [whatsapp-ingest](../implementation/whatsapp-ingest/README.md).
- Instagram was not found in this gateway's channels or plugins; awaiting the
  user's clarification of the affected Instagram integration.

# PLAN — Phase 3: Inbox Intelligence (TG + WhatsApp → classify → auto-route) (2026-05-30) — AWAITING APPROVAL

**Requirements (Boris 2026-05-30):**
1. Scope: ALL unprocessed messages from allowlisted **Telegram + WhatsApp** sources, **max 3 days back**.
2. Classifier: runs **2×/day**, reads ALL unprocessed messages at once, **detailed per-message analysis**; each message may trigger updates in ANY relevant folder under `/Users/boris/Documents/KnowledgeDB/` (hints: people→People, news→News, daily entries/tasks→Daily Notes; also Tasks, Interests, Projects…); **may add a deep-research topic**.
3. **Auto-write** (no per-item approval).
4. **All routes.**

**Mechanism (verified):** `openclaw message read --channel whatsapp|telegram --target <chat> --limit N --json` reads recent messages per source. WhatsApp is linked/healthy (`~/.openclaw/extensions/whatsapp` + `credentials/whatsapp`). TG also has the Telethon `tg-userbot` already running.

## Components (to build)
- **A. Allowlist (TG + WA)** — extend `butler-ingest` to register WA sources: `butler-ingest map <wa-target> news|project:<n>|inbox --platform whatsapp`. `lib/ingest` already has a `platform` field. Strict allowlist; blocklist respected; only allowlisted chats are ever read.
- **B. Pull + buffer + watermark** — `lib/inbox.py`: for each allowlisted source, `openclaw message read … --json`; keep messages with `ts > source.watermark` AND `ts ≥ now−3d`; store raw to `state/inbox-buffer/` (non-vault). Per-source watermark advances after a run → "unprocessed" is exact; the 2×/day runs never double-process (idempotent).
- **C. Classifier cron (2×/day)** → butler dispatches ONE **Opus 4.8** worker (no keys), which:
  1. reads all unprocessed buffered messages,
  2. detailed analysis per message → multi-label classify {person, news, daily-event, task, interest, project, research-worthy, noise},
  3. AUTO-routes each via CLIs / `lib.vault` (source=`ingest-classifier`):
     - person → `People/<name>.md` (append a dated observation; create if new),
     - news → `News/…` (append/digest),
     - daily-event / note → `./bin/butler-daily append`,
     - task / action-item → `./bin/butler-task add`,
     - interest → `./bin/butler-interest add`,
     - project → `Projects/<name>/…` (append),
     - research-worthy → `./bin/butler-research capture` (→ curator/executor),
  4. **Updates to existing notes = APPEND a dated block** (never overwrite human content),
  5. marks messages processed,
  6. posts a short RU TG summary: `📥 Обработано N сообщений: +X People · +Y Tasks · +Z research · …`.
- **D. Policy (`policies/write.yaml`)** — add narrow ALLOW rules for `source: ingest-classifier`: append to `People/**`, `Daily Notes/**`, `News/**`; create `Tasks/*` (with frontmatter); `Interests`. Overwrite/`edit` of human content stays `confirm`. (Required to make "auto" work without breaking write-once/human-content guards.)
- **E. Privacy** — WhatsApp is personal: only allowlisted chats read; content processed in workspace, written to vault only via policy; never sent externally; blocklist honored.

## Open specifics (confirm before build)
- **Classifier engine** = Opus 4.8 (detailed analysis). [propose]
- **Schedule** = 09:00 & 20:00 CT (after morning news / before evening wind-down). [propose]
- **TG path** = use `openclaw message read` for BOTH channels (one unified path), and fold the existing `tg-userbot` news/research keyword-capture into the new classifier (richer). Keep tg-userbot only if it still adds value (project buffering / channel auto-discovery). [propose unify]

## Risks
- `openclaw message read` history depth/coverage per chat — validate in build (may need per-chat `--limit` tuning to cover 3 days).
- Auto-write volume / vault noise — mitigated by: dated-append (no overwrite), dedup by message id, selective classifier, processed-watermark.

**STATUS: APPROVED 2026-05-30 — engine=Opus 4.8 · schedule=12:00+22:00 CT. Implementing.**

### Infra correction (verified live, 2026-05-30)
- `openclaw message read` requires `--target` and is **UNSUPPORTED for Telegram** ("Unsupported Telegram action: read"). So NOT a unified read path.
- **Telegram = ALL chats** (Boris): `tg-userbot` (Telethon) already sees the whole account; widen it to buffer ALL incoming (optional blocklist). NOTE: this means TG content is now buffered transiently (tg-userbot previously stored nothing — privacy posture change, buffer is workspace/non-vault and pruned).
- **WhatsApp = listed chats** (Boris): openclaw WA (baileys linked-device) has NO enumerate-all and no bulk store; only `message read --target <chat>` + policy-filtered live routing. So WA chats are an explicit allowlist (`butler-ingest map <wa-target> inbox --platform whatsapp`); classifier pulls each via `message read`. Boris supplies the WA chat list (help discover).
- Unification happens at the **buffer** (`state/inbox/`), not the read mechanism.

### Build progress (2026-05-30, evening)
- DONE `lib/inbox.py` — unified buffer (buffer_message/pending/mark_processed/prune/status), 3-day window, dedup by message_key. Unit-tested. (WA-pull removed — `message read` unsupported for WA too.)
- DONE `bin/butler-inbox` — add (TG+WA) / pending / mark-processed / status / prune. Smoke-tested.
- TODO (next chunk — CONSEQUENTIAL, confirm before):
  1. `policies/write.yaml` — allow `source: ingest-classifier` writes: append People/**, Daily Notes/**, News/**; create Tasks/* (frontmatter); Interests. (Auto-write requires this.)
  2. People routing helper (append dated observation to `People/<name>.md`).
  3. Classifier cron ×2 (12:00 & 22:00 CT) + Opus 4.8 worker prompt: read `butler-inbox pending`, detailed per-msg classify → auto-route to People/News/Daily/Tasks/Interests/Projects/Research → mark-processed → RU summary (silent in quiet hours at 22:00).
  4. **Widen `tg-userbot`** to buffer ALL incoming dialogs via `butler-inbox add` (optional blocklist) — REQUIRES restarting the live launchd service `ai.openclaw.tg-userbot`; changes its privacy posture (now buffers content). 
  5. WhatsApp: add Boris's 16 chats to `channels.whatsapp.allowFrom`/`groupAllowFrom` + AGENTS.md rule "WA from ingest chats → butler-inbox add, don't reply". Needs jids/numbers for the named contacts/groups (only 4 are plain phone numbers).
  6. AGENTS.md + CLAUDE.md: document the inbox→classify→route pipeline.
  7. TEST: synthetic buffer → real Opus 4.8 classifier run → verify routing into the vault sections.

### Build progress #2 (2026-05-30, late) — classifier core DONE
- DONE `lib/people.py` + `bin/butler-people observe` — dated observations into `People/<name>.md` (create+append, merge-safe). Tested; vault.delete guard correctly refused to delete a person note.
- DONE `policies/write.yaml` — People/** append+create allowed (edit stays confirm). Daily/Tasks/Goals already allowed → classifier reuses existing CLIs.
- DONE `lib/dispatch.py` — new kind `classify` (claude/opus); wake-handler branch updated (curate|classify → acknowledge, no report).
- DONE AGENTS.md + CLAUDE.md — "Inbox classifier (Phase 3)" section with the CLASSIFIER worker prompt.
- DONE crons `inbox-classify-noon` (12:00, announce) + `inbox-classify-evening` (22:00, silent/quiet-hours).
- TEST: dry-run classify on a synthetic buffer (print routing, no writes) — in progress.
- STILL DEFERRED (two live/irreversible switches, need Boris go):
  • widen `tg-userbot` to buffer ALL TG dialogs + restart launchd service (privacy posture change: buffers content).
  • activate WhatsApp: add the 9 numbers (state/inbox/wa-allowlist.json) to channels.whatsapp.allowFrom + a "WA ingest chats → butler-inbox add, don't reply" rule. Named contacts/groups still need jids.

### ACTIVATION (2026-05-30, late) — BOTH SWITCHES LIVE
- ✅ Switch 1 — Telegram ALL chats: `tg-userbot` widened (buffer every dialog → `butler-inbox add`, minus `state/inbox/tg-blocklist.txt`), launchd service restarted (pid live, log confirms new mode). Privacy posture changed: TG content now buffered transiently (non-vault, pruned).
- ✅ Switch 2 — WhatsApp: bound `whatsapp/default → butler` + 9 numbers in `channels.whatsapp.allowFrom` (patch `openclaw.patch-wa-ingest.json5`, backup `openclaw.json.pre-wa-ingest-2026-05-30`). Gateway restarted, WA healthy/connected, allowlist active. Groups stay RESTRICTED (groupAllowFrom empty). Hard rule in AGENTS.md+CLAUDE.md: **WhatsApp = INGEST-ONLY, NEVER REPLY** (butler only runs `butler-inbox add`). tetyana-dyck binding untouched.
- Residual risk (accepted by Boris): butler (gpt-5.5) must honor the WA no-reply rule; watch the first real WA messages.
- Phase 3 COMPLETE: incoming TG (all) + WA (9 chats) → buffer → classifier crons 12:00/22:00 (Opus 4.8) → auto-route People/Daily/Tasks/Interests/Research/Projects.
- Pending real-world: named WA contacts/groups still need jids to allowlist (only 9 phone numbers active).

### News-video quality overhaul (2026-07-17) — voice + visuals (Boris: "критически")
Goal: replace terrible Milena voice; make cards/wording actually explain the material for a visual learner.
- [x] 1. New TTS provider `edge` (edge-tts, free MS neural voices, ru-RU-DmitryNeural default) in lib/news_video.py: pause/[breath]-marker aware, 48k stereo, fallback chain edge → macos → captions-only.
- [x] 2. Make `edge` the default in render_episode + CLI; doctor reports edge_tts; keep macos/openai/none intact.
- [x] 3. Visual layer redesign in create_scene_card: big-stat panel (visual.stat), key-points bullet panel (visual.points 2–4 concrete facts), concrete brief, scene progress indicator N/M; icon becomes secondary decoration.
- [x] 4. Schema v1: document optional visual.points / visual.stat (additive, backward compatible) + validation.
- [x] 5. Worker prompt + SKILL.md: render with --tts edge; require varied phrasing (no repeated openers, narration ≠ headline), require points/stat extraction and concrete visual.brief ("что зритель видит").
- [x] 6. Sync docs: README, live-patches AGENTS.md AND CLAUDE.md (both!), daily cron prompt.
- [x] 7. Tests: update/extend unittest suite; full suite green.
- [x] 8. End-to-end proof: demo episode rendered with edge voice; inspect card PNG + audio; record results here.

Review (2026-07-17, evening):
- Voice: new default `--tts edge` (edge-tts, ru-RU-DmitryNeural, free MS neural voices, no key/billing); honors [pause]/[breath] markers; fallback chain edge → macOS Milena → captions-only. Unit-tested + real synthesis verified.
- Visuals: insight panel now renders visual.stat as a big figure or visual.points as a bullet list (icon demoted to decoration); progress bar + N/M counter on every card; [pause] markers stripped from on-card captions, timeline.json and SRT (was a visible bug).
- Coverage (Boris, mid-task): daily episode MUST cover the 3 most recent News/Daily Digests files + the 1-3 most recent completed deep-research reports, each research as its own finding scene — encoded in worker prompt rule 3 + SKILL.md.
- PUBLISH ROOT CAUSE: openclaw gateway forbids outbound media from workspace-* dirs (hardcoded in local-media-access); no publish had EVER succeeded (zero receipts). publish_run now stages episode.mp4+credits.md into ~/.openclaw/media/news-video/<episode-id>/ (checksum re-verified, cleaned after success). First real Telegram delivery confirmed: messages 4652/4653.
- Deployed to /Users/boris/.openclaw/workspace-butler (lib, bin, prompts, SKILL, schema, AGENTS.md+CLAUDE.md); backup at backups/pre-2026-07-17-voice-visuals/. All 26 unit tests green; e2e render at 1080x1920 verified visually (stat + points cards).

### News-video: 2×/день, дедуп research, лекции, диаграммы (2026-07-17, поздний вечер)
- [x] Кроны: `news-video-morning` 05:00 CT (publish с `--allow-quiet-hours` — явное разрешение Бориса) + новый `news-video-evening` 17:00 CT (id 43f1e567). Оба isolated/butler, без fallback-delivery.
- [x] Дедуп deep research: `butler-news-video covered-research` (скан episode.json завершённых прогонов, inputs_checked + vault://Research источники) — отчёт попадает в видео ровно один раз; воркер обязан исключать покрытые.
- [x] `--allow-quiet-hours` в publish_run/CLI: только для утреннего расписания; approval всё равно обязателен; факт обхода пишется в receipt (quiet_hours_bypassed).
- [x] Профиль `lecture` (10–21 мин, до 80 сцен): по теме/отчёту/папке из vault, главы с резюме, запуск по запросу Бориса через dispatch (PROFILE=lecture, TOPIC=, SOURCE_PATH=). Документирован в AGENTS/CLAUDE/SKILL.
- [x] РЕАЛЬНЫЕ ДИАГРАММЫ (запрос Бориса): visual.diagram — 6 типов (bars/line/donut/timeline/flow/compare), детерминированный PIL-рендер с честными шкалами; данные только из источников; приоритет diagram > stat > points; валидация + JSON-схема; воркер обязан ставить диаграмму при любой структуре в данных, в лекциях — минимум одна на главу.
- [x] 30 юнит-тестов зелёные; все 6 типов диаграмм проверены визуально (grid); covered-research проверен на живых данных (нашёл 4 покрытых отчёта).
- [x] Всё задеплоено в workspace, оба крона обновлены/созданы через openclaw cron.

### Живые фоны — Фаза 1 (2026-07-17, ночь)
- [x] 4 стиля движущихся фонов (aurora/ocean/stars/smoke), выбор по теме сцены; детерминированные лупы 8s (PIL-кейфреймы → ffmpeg minterpolate blend), кэш assets/motion-cache; прогрет для 1080×1920.
- [x] Волна голоса (showwaves cline, draw=full — иначе аддитивный YUV красит в грязно-жёлтый) акцентного цвета в блоке «ГОЛОС»; fade-in карточки; scrim за заголовком.
- [x] Fallback: сбой движка → статичная карточка с warning; image-сцены остаются статичными.
- [x] 32 теста зелёные; кадры проверены визуально; образец отправлен Борису (TG 4662).

## Model upgrade (2026-07-20, Boris: «Поменяй везде»)
- Sonnet 4.6 → **claude-sonnet-5**: agents bamberg-news + tetyana-dyck, gateway defaults (primary + subagents), dispatch routes review/tests/video.
- Opus 4.7/4.6 → **claude-opus-4-8** (1M ctx): dispatch routes code/curate/classify/news + research fallback; gateway defaults.models; contextTokens 80k → 1_000_000.
- Dispatch now pins explicit model IDs (no bare aliases); `_model_key` maps legacy aliases → pinned IDs.
- gpt-5.5 → gpt-5.6 attempted, REVERTED: codex 0.144.6 (latest) returns 400 «The 'gpt-5.6' model is not supported when using Codex with a ChatGPT account». Butler stays on gpt-5.5.
- Smoke-tested: claude -p OK on claude-sonnet-5 and claude-opus-4-8; codex OK on gpt-5.5; gateway restarted, /health live, all 3 agents loaded with new models.
- Backup: ~/.openclaw/openclaw.json.bak-model-upgrade-2026-07-20

## Scheduled video → no Telegram file, notify-only (2026-07-20)
Boris: «Видео по расписанию не должно показываться в Telegram — только нотифицируй когда задеплоено».
- Crons news-video-morning/evening rewritten: idempotency now keyed on publish/youtube.json; SUCCESS→`butler-youtube upload` (standing auth) → one short TG text notification with title+link; worker dispatched with DELIVERY=none and --model claude-sonnet-5; hard limit «never attach/send the video file to Telegram»; OpenAI TTS standing auth now referenced (old cron text wrongly banned it).
- AGENTS.md + CLAUDE.md (workspace-butler): video completion-wake rule split — scheduled daily = YouTube deploy + text notification only; on-demand with explicit DELIVERY=telegram keeps file delivery.
- Bamberg unchanged: it was already YouTube-only, no TG.

## Broll for ALL news themes + speech 1.3× (2026-07-20)
- Butler b-roll: 18 → 53 themes, 77 → 516 CC-photos (police, fire-rescue, courthouse, school, hospital, medicine, weather-storm/snow/heat, flood, wildfire, highway, airport, train, housing, construction, retail, factory, energy, wind-solar, farm, election, supreme-court, military, nato, kremlin, ev-car, robot, smartphone, cybersecurity, federal-reserve, bank, startup, pharma, stadium; fixed empty ai-chip/developer). Worker prompt lists all themes grouped by section.
- Bamberg b-roll: 24 → 36 themes, 138 → 275 photos (+kyiv, kremlin, hospital, pharmacy, supermarket, deutsche-bahn, energy, school, courthouse, construction, weather-storm, garden-flowers). Worker prompt updated (both copies).
- Speech tempo: `TTS_TEMPO = 1.3` in `_convert_audio` (pitch-preserving ffmpeg atempo, applies to openai/edge/macos speech; pauses stay real-time). All 3 renderer copies synced; functional edge-tts test OK; tests 20/20 + 11/11 passed.

## Perplexity search layer (2026-07-20, Boris: «поиск не только через Сонет — x.ai или Perplexity»)
- Butler collector (`lib/news_sources.py`): `ai_search` block — Perplexity `sonar` sweep per section (11 queries), key read from openclaw.json plugins.entries.perplexity.config.webSearch.apiKey; failures non-fatal (feed_errors). Live-tested: markets query returned real index levels + 10 cited sources.
- Bamberg collector (`lib/bamberg_sources.py`, both copies): same layer, 11 German/topic queries (bamberg, franken, laws-pensioners, medicine-heart, senior-life, ...).
- Worker prompts (butler + bamberg, both copies): ai_search = CANDIDATES only, every fact verified on cited publisher pages.
- x.ai/Grok: no API key present — not wired; ask Boris for key if wanted.

## Evening v2: rendered + deployed after broll incident (2026-07-20)
- daily-2026-07-20-evening-v2: 27 scenes / 6:30 / cedar 1.3× / photos+maps on scenes → https://youtu.be/dI_QBwrfKuk (public); TG got link-only notification (new policy worked).
- Incident: worker's broll copies + library mass-download were HTML rate-limit pages (see lessons L-2026-07-20-broll-html). Fixed loader (magic bytes + throttle + 429 retry, both services), purged broken files, re-downloaded episode themes, re-replaced 17 draft photos thematically, re-rendered directly (worker had backgrounded render again → died with session; prompt hardened).
- Both libraries rebuilding in background with fixed loader.

## Бамберг News → 16:9 для телевизора (2026-08-01, Boris)
Требования Бориса: (1) горизонтальные картинки и видео — смотреть на ТВ; (2) картинка должна СМЕНЯТЬСЯ; (3) карта показывается ЦЕЛИКОМ, рядом видны расчёты/графики; (4) скорость речи 1.0, а не 1.3.
Решения (утверждены в диалоге): охват — только Бамберг (AI Butler News остаётся 9:16 и 1.3×); вёрстка — сплит (медиа справа целиком, текст+данные слева, субтитры снизу); заставки intro/outro — перегенерировать через Veo в 16:9 (~$1.20).

- [x] 1. Формат по профилю: `PROFILE_RULES["bamberg-daily"]["format"] = 1920x1080/30`; helper `episode_format(episode)` (episode.format > профиль > дефолт 1080×1920); все точки чтения формата переведены на helper (validate_episode, create_scene_card, render_episode, veo_plan, make_demo_episode). `bamberg_news.validate`: требовать landscape.
- [x] 2. Ландшафтная вёрстка карточки: `create_scene_card` ветвится по ориентации, портретный путь НЕ трогаем (регресс butler). Новый `_create_scene_card_landscape`: scale=height/1080; верх — прогресс+бейдж+статус+N/M; левая колонка (до 45.5%) — кикер, заголовок, подводка, панель данных; правое «окно» (48.5%…) — медиа; чипы источников под окном; нижняя полоса «ГОЛОС» + субтитры + волна. Если медиа нет — панель данных занимает правое окно.
- [x] 3. Окно медиа с contain-вписыванием: `_render_video_scene_windowed` — размытый затемнённый cover-фон кадра (gblur) + видео/фото, вписанное ЦЕЛИКОМ в окно (force_original_aspect_ratio=decrease, центрирование через overlay-выражения); карточка-оверлей рисует рамку окна и оставляет внутренность прозрачной.
- [x] 4. Сменяющаяся картинка: `visual.broll_paths` (2–4 файла, `broll_path` остаётся для совместимости); `_slideshow_clip` — Ken Burns на каждом кадре + кроссфейд `xfade`, длительность подгоняется под сцену, детерминированно, кэш в run-dir.
- [x] 5. Карты целиком: `visual.fit` ("cover" по умолчанию, "contain" — без обрезки и без Ken Burns); для файлов из `assets/maps/` валидатор ТРЕБУЕТ `fit:"contain"`; `bamberg_maps.render_map` и `bin/bamberg-map` — дефолт 1400×900 (было 1080×1620).
- [x] 6. Геометрия движущегося фона и волны голоса — из общего лэйаут-хелпера (ландшафт: волна в нижней полосе); лупы motion-cache сами пересоберутся под 1920×1080.
- [x] 7. Заставки: перегенерировать intro.mp4/outro.mp4 в 16:9 через `generate_veo_assets` (те же промпты, veo-3.1-fast, 720p, 6s, ≈$1.20, approval-строка Бориса), сохранить в `assets/veo-brand/`, старые вертикальные — в `assets/veo-brand/9x16/`.
- [x] 8. Темп речи: `tts_tempo` в PROFILE_RULES (bamberg-daily = 1.0, остальные 1.3) + опциональный `episode.audio.tempo`; `make_scene_audio`/`_convert_audio` берут его оттуда. Butler не меняется.
- [x] 9. Промпты и доки (ОБЕ копии: implementation/bamberg-news + workspace-bamberg-news): 16:9 1920×1080/30, обязательный слайдшоу 2–4 фото на фактическую сцену с кредитами на каждое, `fit:"contain"` для карт и любых информационных изображений, новая команда карты, новые заставки; AGENTS.md + CLAUDE.md синхронно.
- [x] 10. Тесты: ландшафтная карточка (геометрия/рендер), слайдшоу (математика сегментов), contain-валидация карт, разрешение формата и темпа по профилю; прогнать оба набора (news-video + bamberg-news), плюс портретный smoke-рендер butler.
- [x] 11. Деплой: репо → `~/.openclaw/workspace-bamberg-news/` (+ синхронизация общего рендерера в workspace-butler), контрольный превью-рендер эпизода с картой и слайдшоу, визуальная проверка кадров. Публикацию на YouTube не запускаю без отдельного слова.

### Ревью (2026-08-01)
- Общий рендерер ветвится по ориентации: портретный путь не тронут — карточки для профилей daily/deep-research/lecture/butler-daily рендерятся ПОБАЙТОВО идентично прежним (сверка старого и нового модуля по sha256), геометрия волны голоса совпадает.
- Приоритет содержимого на сцене решён явно: карта (`fit=contain`) всегда получает окно; декоративное фото уступает окно реальной диаграмме и уходит в размытый фон. Из-за этого погодный виджет не втискивается в узкую колонку — а раньше падал (ValueError на инвертированном прямоугольнике); добавлена страховка DIAGRAM_MIN_BOX_HEIGHT + клэмп в _draw_weather.
- Тесты: news-video 40 (было 32), bamberg-news 14 (было 11) — зелёные. Тестом найден реальный пробел: проверка «в слайдшоу только фото» не срабатывала без пути эпизода — исправлено в валидаторе.
- Сквозная проверка на живом workspace: 1920x1080/30, карта 1400x900 видна целиком, слайдшоу меняет кадр, темп речи 1.0 (замер edge-TTS: 9.71s против 7.66s на 1.3), заставки 16:9 (Veo, $1.20, авторизация boris:2026-08-01). Превью: ~/Desktop/bamberg-16x9-preview/.
- Регресс butler: сквозной портретный рендер (в т.ч. broll + Ken Burns) 360x640, темп 1.3 — без изменений.
- Побочно: из живого state/bamberg-news-worker-prompt.txt убраны 3 блока RUN_ID/AS_OF/SLOT, которые агент дописал в ФАЙЛ (крон просит «append only» — имелось в виду к инструкции в сообщении, не к файлу). Текст кронов не трогал.

### Дата и время в заголовке YouTube (2026-08-01, Boris: «В названии видео должна быть дата и время»)
- [x] `bamberg_news.episode_title()` — заголовок = `episode.title` + дата/время из `as_of` в таймзоне эпизода («Бамберг: главное к этому часу — 1 августа 2026, 18:20»); передаётся в `butler-youtube upload --title` из `publish_to_youtube`. Составляется КОДОМ, а не воркером: промпт забыть можно, код — нет.
- [x] Длинный заголовок: сначала отбрасывается год, затем урезается сам заголовок — штамп времени переживает лимит YouTube в 100 символов всегда (тест поймал обратное поведение в первой версии).
- [x] Битый/отсутствующий `as_of` не блокирует публикацию — откат к простому заголовку.
- [x] Тесты bamberg-news 19 (было 14), включая проверку, что `--title` реально доходит до загрузчика. AGENTS.md (обе копии) обновлён.
- [ ] Уже опубликованное видео QUzh2S22K3U переименовать не удалось: токен канала имеет только `youtube.upload`+`readonly`, а `videos.update` требует полного скоупа `youtube`. Нужно решение Бориса: переименовать вручную в Studio или переавторизовать токен с более широкими правами.

### Butler News уходил на личный канал (2026-08-02/03, Boris: «почему он в мой канал их вставляет»)
Диагноз: токен профиля `default` был привязан к личному каналу UCPKq_BG38JOwIm1Kabuo7NA («Boris Tsekinovsky») — канал выбирается один раз на экране согласия Google, и у butler НЕ БЫЛО никакой проверки цели (у Бамберга она есть: state/youtube-destination.json + youtube_status(expected_channel_id)). Поэтому 30 выпусков с 24 июля молча ушли на личный канал.
- [x] Аллоулист канала в самом загрузчике: `_destination_path` / `configure_destination` / `expected_channel` / `assert_destination` в `workspace-butler/lib/youtube.py`; файл лежит РЯДОМ С ТОКЕНОМ (`<creds>/destination.json`, для профиля — `destination-<profile>.json`), поэтому каждый набор кредов несёт свой канал.
- [x] Проверка вызывается перед сетевой записью в ОБОИХ путях загрузки: `publish_run_to_youtube` и `upload_arbitrary_file`. Нет файла — нет дополнительных ограничений (обратная совместимость).
- [x] CLI: `butler-youtube set-destination <channel-id> [--profile]`.
- [x] Привязки: butler → UCVGAJVsOxLsNHTZcSqNHKaw (Butler AI News), bamberg → UCX2O-1pzAccTlERnVU2fLlQ (Bamberg AI News).
- [x] Проверено вживую: до переавторизации загрузка отклонялась с указанием обоих каналов; после `butler-youtube auth` (Борис выбрал Butler AI News) сверка проходит. 25 тестов в наборе butler, 5 новых — на эту защиту.
- [ ] 30 старых выпусков остались на личном канале: YouTube не переносит видео между каналами. Решение Бориса — оставить, удалить вручную в Studio или перезалить из локальных прогонов (квота: максимум 6 загрузок в сутки).
- [ ] `lib/youtube.py` существует ТОЛЬКО в живом workspace, в репозитории копии нет — тесты на защиту живут там же и потеряются при копировании тестов из репо. Стоит завести копию в implementation/.

---
## PLAN — Категоризация, дедуп и архив deep research (2026-08-03, Boris: «старые архивировать, категории автоматом, сливать 2-3 в один»)

### Диагноз (замерено 2026-08-03)
- `Research/AI Generated Research/` — **279 отчётов, 5.2 МБ, плоским списком**, ~4.3/день с 30 мая.
- `Research/To Research/` — **274 стаба**; куратор перечитывает всю папку каждый день в 11:00.
- Дедуп сегодня только два: точное совпадение slug и путь исходного To-Research документа
  (`lib/research.py:170-185`). Семантического дедупа нет.
- По эмбеддингам из `state/memory-index.db` (среднее чанков, косинус): **50 пар ≥0.90**,
  128 ≥0.85, 265 ≥0.80. Примеры: 8 отчётов про экспортный контроль США над frontier-моделями,
  5 про конвергенцию AI-coding стека, 4 про Anthropic IPO, 4 про Kimi K3, 3 про tokenmaxxing.
- 19 июня 5 отчётов повторены буквально (тот же slug, другая дата) — потому что
  `semantic-reindex-nightly` идёт в 03:30, а drain в 14:00: **свежесохранённый отчёт в тот же
  день невидим ни для одной проверки**.
- Блокер: `policies/write.yaml` под `Research/**` разрешает только `create`.

### Решения Бориса
1. Категории — LLM придумывает свободно (не фикс-список).
2. Слияние — авто по порогам: ≥0.90 → refresh; 0.80-0.90 и 2-3 соседа → merge.
3. Архив — `Research/Archive/<год>/` внутри vault, через правку политики.
4. История — разложить все 279 по категориям + слить только близнецов ≥0.90 (с подтверждением списка).

### Фаза 0 — страховка
- [ ] Полная копия `Research/` → `backups/research-2026-08-03/` (workspace, вне vault)

### Фаза 1 — фундамент (код)
- [x] `lib/vault.py`: примитив `move(old_rel, new_rel, **meta)` — через `decide()`, со снапшотом
      и аудитом, как `delete()`. Сейчас его нет вообще.
- [x] `policies/write.yaml`: правила `kind: move` под `Research/AI Generated Research/**` и
      `Research/To Research/**` при `managed_by: ai-butler` (та же защита, что уже стоит на
      удалении стабов). Ничего чужого butler двигать не может.
- [x] `lib/embeddings.py`:
      - `doc_vector(rel)` / `doc_vectors(prefix)` — средний L2-нормированный вектор отчёта;
      - `index_file(rel)` — инкрементальная индексация одного файла **сразу после сохранения**
        (закрывает дыру, из-за которой 19 июня повторились 5 отчётов);
      - исключить `Research/Archive/**` из `_index_targets()` — архив не мешает поиску.
- [x] `lib/research.py`:
      - `similar(text, k=8)` → соседи по **готовым отчётам И по темам в очереди**
        (две темы одного дня тоже могут быть дублями). Ollama недоступна → пустой список,
        режим `new`, запись в лог — пайплайн не падает.
      - Реестр категорий `state/research-categories.json` + `resolve_category(name)`:
        точное совпадение slug → семантическое ≥0.85 к существующим → иначе новая.
        Куратор называет категорию свободно, реестр не даёт расплодиться синонимам.
      - `Topic` += `category`, `mode` (new|refresh|merge), `supersedes: list[str]`.
      - `capture()` вызывает `similar()` и сам проставляет mode/supersedes по порогам.
        Группа для merge — **максимум 3 и все пары взаимно ≥0.80** (полная связность, не цепочка:
        на 0.80 одноцепочечная кластеризация склеила 40 файлов в один ком — так делать нельзя).
      - `save_report()` пишет в `<category>/<date>-<slug>.md`, кладёт `category`/`mode`/`supersedes`
        во frontmatter, переносит вытесненные в `Research/Archive/<год>/`, индексирует новый файл.
      - `archive(paths)`, `sweep(--older-than N)` — ручной/ежемесячный вынос старья.
- [x] `bin/butler-research`: `--category` у capture; новые команды `similar`, `categories`,
      `archive`, `sweep`; `show --json` отдаёт новые поля.

### Фаза 2 — промпты пайплайна
- [x] `state/deep-research-worker-prompt.txt` — ветка по MODE (воркер уже читает тему по slug,
      команда диспатча не меняется):
      - `new` — как сейчас;
      - `refresh` — прочитать вытесняемый отчёт, искать **только то, что изменилось** с его даты,
        выдать полную замену;
      - `merge` — прочитать 2-3 отчёта, явно свести противоречия, выдать один отчёт,
        секция источников = объединение всех оригиналов.
- [x] `state/curate-worker-prompt.txt` + AGENTS.md §Research pipeline: куратор передаёт
      `--category "<имя>"` и больше НЕ отсеивает похожие темы вручную — это теперь работа `capture`.
- [x] AGENTS.md и CLAUDE.md править синхронно (обе копии в workspace).

### Фаза 3 — разовая миграция 279 отчётов
- [ ] Кластеризация 279 по эмбеддингам + LLM-именование групп → `state/research-migration-plan.json`
- [ ] **Показать Борису список категорий с количеством файлов** → после «да» разложить
- [ ] **Показать Борису список близнецов ≥0.90 парами** (~18-20 групп) → после «да» запустить
      merge-воркеров и убрать оригиналы в `Research/Archive/2026/`
- [ ] Стабы завершённых тем → `Research/To Research/_done/<год>/` (куратор перестаёт читать 274 файла)
- [ ] Переписать пути research в `runs/*/episode.json` за последние 14 дней, иначе
      `butler-news-video covered-research` перестанет узнавать перемещённые отчёты и покажет их в видео дважды
- [ ] `./bin/butler-reindex --full`

### Фаза 4 — проверка
- [ ] Тесты в `tests/`: пороги `similar()`, нормализация категорий, путь+supersede+архив в
      `save_report()`, отказ политики на move чужого файла, полная связность группы merge
- [ ] Живой прогон capture→drain на тестовой теме; отдельно проверить, что дубль, созданный
      в тот же день, ловится (та самая ошибка 19 июня)
- [ ] `./bin/butler-doctor`, `./bin/butler-selfcheck`

### Открытый риск
Свободные категории (выбор Бориса) без реестра за 2 месяца дадут 40 категорий-синонимов —
ровно та же проблема, что и с самими research'ами. Поэтому в план заложен реестр с
семантическим сопоставлением ≥0.85. Если и он поплывёт — ежемесячный `sweep` предложит
слить категории.

### Выполнено 2026-08-03 (Фазы 1-2)
Тесты: 45 проходят (20 новых в `tests/test_research_dedup.py`, 25 существующих не сломаны).

**Отклонение от согласованных порогов — калибровка.** Согласованные 0.90/0.80 были
измерены «документ против документа», а на этапе capture есть только строка темы.
В этой шкале сходство темы с её СОБСТВЕННЫМ отчётом не превышает 0.87 — порог 0.90
не сработал бы никогда. Померил обе шкалы на корпусе из 279 отчётов и 295 тем:
- тема↔тема: близнецы медиана 0.814, остальные медиана 0.331; на 0.88 — 4 ложных
  срабатывания на 74k пар. Точно, но слепо к «короткий телеграм-пост vs развёрнутый
  вопрос» («Ах да, еще Sonnet 5 вышел.» даёт 0.58 против настоящего отчёта о Sonnet 5).
- тема→документ: свой отчёт на 1-м месте в 97% случаев, но шкала сжата.
Итог — три зоны вместо одного порога: certain (0.88/0.85) решает автоматически,
серая зона (0.60/0.68) уходит воркеру с кандидатами, ниже — new. Чистый порог ловит
58% настоящих дублей, порог + суждение воркера — 94%, при медиане 2 кандидата на тему.
Добавлен четвёртый режим `check`, которого не было в плане.

**Найдено попутно (нужно решение Бориса):**
- 22 записи очереди указывают на отчёты, отсутствующие в семантическом индексе.
  5 из них — сегодняшние (ровно та дыра, что закрыта `index_file`). Остальные 17
  (26-28 июля) созданы успешно — аудит `logs/obsidian-writes.jsonl` показывает
  `allow` и реальные размеры (25429, 13833, 21624 байта), — но ночная переиндексация
  их молча пропускала: `except Exception: continue` без счётчика и лога. Вероятная
  причина — вытеснение файлов в iCloud (~/Documents синхронизируется). Эти 17 отчётов
  невидимы и для `butler-recall`, и для нового дедупа.
  Сделано: пропуск больше не молчит — счётчик `skipped` + строки `[index] SKIPPED`
  + предупреждение в выводе `butler-reindex`. Диагностика самой причины требует
  доступа к vault, которого у меня нет.
- Починен баг в `move()`: `reason` из `**meta` конфликтовал с позиционным аргументом
  `_audit()` (TypeError, который глушил `try/except` в `archive_report`).
- Починена справка `butler-research`: BSD sed не понимает `\?`, справка всегда
  печаталась с решётками.

### Блокер Фазы 3
Мой процесс не имеет доступа к vault: `/Users/boris/Documents/KnowledgeDB` даёт
`PermissionError` (macOS TCC на ~/Documents). Миграция 279 отчётов, бэкап и
перенос стабов требуют либо Full Disk Access для терминала, либо прогона через
`butler-dispatch` (у гейтвея доступ есть — ночная переиндексация работает).

## Owner request 2026-10-24 · Butler panel: console look and a real timeline
- [x] Console theme for the whole window (dark phosphor palette, monospaced face, forced dark appearance)
- [x] Dialogue text dump replaced by a timeline feed: time · who · kind, text, pictures; newest at the bottom, follows new entries only while the reader is at the bottom; service events can be hidden
- [x] Service side: events carry `who`; `feed` in `ui-state` merges dialogue, images and the Telegram notices from butler-core (`delivery.list`, shown only while the verified owner is present)
- [x] Shipped: ambient 0.2.0 (verify.py PASS, 432 tests), butler-core 0.3.1 (`delivery.list` carries text); panel relaunched, service restarted (no gateway restart)
- [ ] Owner feedback on the look after real use; "Butler does not understand me" stays a separate item (REQ-028 paused)

## Review · 2026-10-24 (goal: implement butler-modular-core-and-reliable-tasks)
- Shipped: butler-core 0.1.0 → 0.12.0 (ConfigVersion 11), butler-core-bridge 0.1.0, butler-ambient 0.1.0 → 0.3.2.
  All eleven waves W0–W11 are deployed behind switches; every migrated scenario has a compatibility harness that
  runs the installed workspace library; `verify.py` runs five suites (core 197, System 1 4, bridge 9, ambient 460,
  workspace 25) and writes evidence/results.json; VERIFICATION.md maps REQ-021…027 to evidence.
- Owner answers written to the spec as DEC-039…065 (core), DEC-001 (email), DEC-001/002 (conversation); two new
  features specified from mid-goal requests (email digest, conversational skill) and delivered.
- Hand edits under docs/features this round: discussion.md entries made before the discussion tool was found
  (lesson recorded), and implementation/plan.md task statuses (no tool exists for plan items).
- Open (live evidence only): 👌 receipt latency (no owner message admitted yet), first real YouTube upload,
  vault write, Tatyana PR, scheduled mail digest, System 3 lesson — each is recorded automatically as metadata.
- Deferred, recorded: vault move/rename stay on the local policy path; System 2 clustering of feedback summaries
  (DEC-059); object pointing (REQ-030 AC3) and the labelled calibration set (REQ-033 AC2) of the conversation feature.

## Owner feedback round · 2026-10-24 afternoon (ambient 0.3.3)
- [x] Panel feed: incremental rows, reading anchor, follow only at the bottom (owner: «всё перерисовывается, скролить не могу»)
- [x] One feed line per streamed reply; passive-hearing and dialogue «heard» lines merged; speech cut at sentences
- [x] Background analysis yields to every routed utterance regardless of model; recall budget 6 s; recall timing in the audit
- [x] REQ-036 alone + quiet desktop = default addressee (desktop.py: lsappinfo + system-audio level); tests in test_desktop/test_streaming
- [ ] REQ-037 desktop control (draft) — scope to be set by the owner
- [ ] Live check after a few owner turns: feed single lines, knowledge_state=ready in the audit, alone_quiet=true when alone

## Closure · 2026-10-24 (owner: «Закрой все открытые фичи и баги»)
- [x] BUG-001…009 closed in MarkView
- [x] Plan issues of the core (I-1…I-8) and vision (I-1…I-29) features marked verified; closing note added to every feature's discussion
- [x] All four features archived: vision-and-ambient-awareness, modular-core, conversational-skill, email-digest
- Carried over as drafts for a future feature: REQ-037 desktop control (conversational), REQ-028 (vision, superseded)

## Turn-taking · 2026-10-24 evening (ambient 0.3.4, new feature butler-turn-taking-when-to-stop-speaking-and)
- [x] Stop only on a real interruption (name / owner stop word / owner follow-up); other voices, fragments, coughs ignored
- [x] Committed turns survive lease blips and one-second source gaps; Pause/consent still immediate
- [x] Meeting quiet debounced (3 checks), app label shown; speech needs 0.3 s of voice (sensing + passive hearing)
- [x] Quiet-desktop rule in the prompt only when it applies
- [ ] Live check: owner turns answered without the name; no cancellations with reasons voice-unrecognized / microphone-unavailable / meeting-started while alone
- [x] 0.3.5: lease count survives verified silence for 10 s (REQ-036 of turn-taking), soft lease loss deferred inside a committed turn, capture exceptions logged with type and kept out of the lease
- [ ] Dark room: camera luminance 21/255 at 18:25 — tell the owner; voice-only lease needs ~3 s of his speech
- [ ] Periodic 1-s microphone capture exception every ~110 s: read capture_error in status after the next occurrence and fix the cause

## Attention architecture rebuild · approved by the owner 2026-10-24 (feature butler-attention-architecture-knowing-whom-the-owner-is)
Owner answers: rebuild on Pipecat + Smart Turn v3 (BSD-2, local); camera stays continuous and local (DEC-001/DEC-038 kept).
- [x] P0 (0.3.6): default addressee only when facing the Mac; interruptions only by real words
- [x] P1 attention state machine (0.3.7): idle / engaged / busy / paused; busy from other voice, second face, looking away while talking ≥10 s, mic app, meeting, call app in front, vision «phone at ear» on a lit frame; busy = record only, name/stop word only; panel shows transitions
- [ ] P1 addressee judge: structured inputs (state, lexical, ASR confidence, gaze, lips, session recency) → bounded local LLM + hard rules; audit every decision
- [ ] P2 Pipecat pipeline: native AEC PCM → Silero VAD → Smart Turn v3 → Whisper server → addressee gate → Ollama → TTS worker; MinWords(3) + stop words + owner-voice interruption; lease sets scope at turn start only
- [ ] P2 remove feed/_barge/_turn paths; keep privacy invariants, Full Pause, consent, thresholds
- [ ] P3 labelled set from the panel («это мне / не мне»), metrics: false replies in calls, missed questions, noise interruptions, time to first word
- [x] Smart Turn v3 in its own turn-env + resident worker (0.3.8), judging every microphone turn in SHADOW: audit `smart_turn.complete_p` vs `old_rule_unfinished`; evaluate after a day of real speech (spool keeps only ~5 utterances; synthetic fixtures inverted)
- [ ] After ≥50 shadow samples: compare, then let Smart Turn decide end of thought (P2)
- [x] 0.3.10 (DEC-039 attention): unnamed speech without a lease → general turn unless busy; dialogue on its own model instance `qwen3.5:9b-dialogue` (OLLAMA_MAX_LOADED_MODELS=5 in the Homebrew launch agent); analysis holds while anyone speaks; Whisper confidence gate (logprob ≥ −1.0, no_speech ≤ 0.6) + initial prompt with the names
- [ ] Watch: `low_confidence_dropped` and `last_quality` in the recognizer diag; first_token_ms of the dialogue model after the split (target < 1 s)
- [ ] The Ollama.app menu-bar instance keeps failing to bind 11434 behind the Homebrew service — tell the owner, remove one of them
- [x] 0.3.11 (DEC-040 attention): direct second-person speech with nobody around → addressed at 0.6; name in any case + second person overrides an unsure judge; deploy.py orders wheels numerically
- [ ] Proactive remarks («он должен появляться естественно, когда что-то нужно сказать») — advice path exists (3/day, quiet hours) but the owner has not seen one; review candidates and delivery after the attention machine settles
- [x] 0.3.12: panel refresh no longer cancels committed turns; direct speech counts only seen/heard company; Whisper -nlp (no per-request language detection); Ollama: Homebrew service owns :11434 with flash attention, KV q8, max loaded 5, 2 parallel slots; dialogue back on qwen3.5:9b (copy shares the runner)
- [ ] Tell the owner: remove Ollama.app from Login Items (it steals the port with worse settings)
- [ ] Phone call in the dark: no sensor → spoken «я на звонке» / «я свободен» (next deploy); light restores the camera signals


## Dialogue continuity · 2026-10-25 morning (ambient 0.3.14)
Owner: «диалог не поддерживает — только 1 короткая фраза, на продолжение не реагирует»; «никого рядом не было». Turn audit: private turn 26 replied, then 21 general turns `not-addressed / general-needs-address` with `conversation_active: false`; attention went BUSY `talking-to-person` from one lit frame with one face.
- [x] One session for both modes: `Conversation.conversation_active()` = attention ENGAGED or private/general recency; used by both turn paths; a general answer also calls `attention.engaged()`
- [x] Vision `talking_to_person` counts only when the scene has ≥2 faces (single-frame judge cannot tell the camera from a person)
- [x] Vision no longer delays the reply: `_look_and_veto` runs in parallel and cancels the turn only on a real busy verdict (was a 3-s join before every unnamed reply)
- [x] Passive hearing marks `asr-empty` when ≥1 s of speech recognizes to nothing (the owner saw nothing at all)
- [x] whisper-server `-lpt` back to −1.0 (default); the Python `confident()` gate at the same floor decides and counts
- [x] Smart Turn shadow also judges general turns (0 samples after a day: the owner is unverified most of the time)
- [ ] Live: follow-ups after a first answer get replies without the name; `asr-empty` and `low_confidence_dropped` counts after the owner's next test
- [ ] Lease flaps between turns in daylight (`lease_loss_deferred` 275/12 h): find why the face check drops the owner while he faces the camera

## «Один дома» · 2026-10-25 (ambient 0.3.15, DEC-066 attention)
Owner: verification should be the exception; alone is the norm; partner is «своя»; commands = review + «да». Audit: turns 3/5 hit «Не удалось подтвердить ваш голос» (per-utterance voice re-check), lease blinks (2.5 s) cancel pending commands.
- [x] DialogueGate: open after three verified owner checks (thresholds untouched) → hold until company (certain non-trusted face/voice, a crowd of unidentified faces), 15 min without the owner, or an explicit close; staleness never closes an open session
- [x] Trusted ids = owner + identities of kind `household` with an active agreement; passed to the gate and to the per-second microphone checks
- [x] service._invalidate: only hard reasons (pause, consent, settings, enrollment, stop) close the session and clear pending commands
- [x] listening: private route while the session holds and no non-trusted voice was certain during the utterance; «checked» no longer demotes to general
- [x] voice_commands: the «произнесите полностью» re-verification only when company spoke; texts updated
- [x] cli: `context --kind household`; owner instructions for enrolling the partner (enroll-live with her consent)
- [x] tests: test_voice_identity rewritten for open/hold/close; capture-pipeline, general-dialogue and turn-taking expectations updated
- [ ] 0.3.15 deploy; live: a task request → review → «да» executes; no «подтверждение владельца» while alone

## Voice brain = butler agent · 2026-10-25 (ambient 0.3.16, DEC-067 attention)
Owner: «уровень понимания такой же, как у меня в Кодексе или в Клоде… то же самое, только плюс голос и зрение». Audit: local 9B command interpreter took 14 s and classified a task as silent. Answers: same agent as Telegram; words + frames on request; actions as in Telegram.
- [x] `brain.py`: OpenAI-compatible endpoint of the gateway (loopback, bearer token from openclaw.json, session `agent:butler:voice`, model override `anthropic/claude-sonnet-5`: 2.4–2.7 s vs 13–63 s for gpt-6.1-sol); SSE read, cancel by token, stats in the panel
- [x] Private turn: name alone decides (no local judge); otherwise the local model judges the addressee only (INTENT_SCHEMA); the agent answers; a camera frame goes only on a look request and only when nobody else is in the frame; gateway failure → local reply
- [x] Local controls stay local (`local_control`: meeting, pause, camera, microphone, voice, enrollment, lists); everything else goes to the agent with its Telegram rules
- [x] `voice_brain` preference (agent/local); deploy sets `voice_brain=agent` in config.json; tests default local
- [x] Gateway: `gateway.http.endpoints.chatCompletions.enabled=true` — the gateway restarted itself on the config write (L-2026-10-25-6; tell the owner)
- [x] Smart Turn worker fixed (run by file path; .venv site-packages on PYTHONPATH shadowed stdlib typing); meeting quiet no longer cancels a committed turn
- [ ] Live: first word within ~4 s; a task request handled by the agent; Smart Turn samples growing
- [ ] Screen frames on request («что на экране») and the core metadata record of each voice request (DEC-067 item 5)
- [ ] Panel: show the agent reply source and latency; label «это мне / не мне» (REQ-018)

## Progress while the agent works · 2026-10-25 (ambient 0.3.17)
Owner: «он всегда должен отвечать как можно скорее… сказать „сейчас посмотрю“… прогресс, не тишина». Audit: the agent took 35 s (tools), the reply was then cancelled with generation-or-permission-changed (the session re-opened during the wait: cause to be seen in the new close log); a 20-second direct question was rejected by the local judge at 0.95.
- [x] `_brain_reply` runs the agent in a thread: «Сейчас посмотрю.» after 3 s, a short phrase every 10 s; never silence
- [x] Direct speech (alone, second person) outranks the local judge (`_addressed(direct=True)`); company/busy still veto
- [x] DialogueGate keeps a close log with reasons; the feed shows «Личная сессия открыта/закрыта: причина»; panel exposes session_closes
- [ ] Live: find why the session re-opened during the 35-s wait (closes log), then decide
- [ ] Faster first word: the agent's own tools take long; consider a two-stage reply (quick acknowledgement from the agent, then the result)

## Native audio helper death · 2026-10-25 (ambient 0.3.19)
Owner: «мне не отвечают»; audit 12:02: `voice.audio ready=false`, meeting `detector-unavailable` → quiet → BUSY; the agent turn was cancelled when its reply tried to play; the service had silently fallen back to FFmpeg capture without echo cancellation. The helper (butler-audio) had exited unnoticed; its AVAudioEngine followed the system default output (AirPods) and had no configuration-change handling.
- [x] Helper exit recorded (`audio_exits`: at, code, stderr tail) and the helper restarted at once, up to 3 times in 2 min, before the AEC-less fallback
- [x] Playback pinned to the selected device's speaker (Jabra); engine restarts on AVAudioEngineConfigurationChange; `playback_device` reported
- [x] Meeting detector unavailable = available, not quiet (DEC-066: unknown is not busy)
- [x] Worker-loop cancellations now record `where` (function:line) and `voice_ready`; voice-unavailable cancel named
- [x] Panel relaunch only if it was running and in the background (`open -g -j`); never raise the owner's windows (L-2026-10-25-7)
- [ ] Live: why did the helper exit at ~12:02 (first `audio_exits` record will say); AirPods connect/disconnect as the suspected trigger

## Agent timeout · 2026-10-25 (ambient 0.3.20)
Owner: «на просьбу прочитать почту говорит… не могу сделать снимок экрана». Audit: brain TimeoutError at 45 s (mail tools are slow), four progress phrases, then the local fallback improvised from its image-aware prompt.
- [x] Agent timeout 150 s; on a timeout an honest fixed sentence, no local improvisation (test_attention)
- [ ] Live: mail request answered end to end; measure how long the agent's mail tool takes; consider a two-stage reply from the agent itself

## Long agent work · 2026-10-25 (ambient 0.3.21)
Owner: «задачи могут быть длиннющие, по часам… за две с половиной минуты он должен что-то ответить и передать сообщение». Design: no cut-off of the work; the conversation is freed instead.
- [x] After 60 s of agent work Butler says «Это долгая работа…», the turn ends, the HTTP wait continues in a background thread (30-min ceiling), the result is queued and spoken at the next idle moment («Готово. …»); a failed wait is reported as a remark
- [x] The preamble asks the agent to answer fast for long work and report the result when done
- [ ] Live: a mail request → quick acknowledgement or detached result; verify the agent's own long tasks (Codex) report back through Telegram and voice
- [ ] Later: let the agent push results to the voice session (needs a gateway → ambient path) instead of holding HTTP for long work

## «Готово. Error: internal error» · 2026-10-25 (ambient 0.3.22)
Gateway log 17:32–17:34Z: the voice session's Sonnet 5 runs through the `claude-cli` provider (the owner's Claude subscription); the detached mail turn ran 95 s, then the owner's next question reused the same session → «cli session reset reason=system-prompt», the running turn failed with FailoverError, and the endpoint returned the text «Error: internal error», which Butler spoke as a result.
- [x] One turn at a time per session: a question during a detached task goes to `agent:butler:voice:aside` (2-s lock wait) instead of killing the running turn
- [x] Reply text that is an error («Error: …», «FailoverError…») is a failure: an honest sentence, never «Готово. Error»
- [ ] Live: mail request again; watch that the detached result arrives and that an aside question does not disturb it
- [ ] Note for the owner: the voice brain runs on his Claude subscription through the Claude CLI provider (not the API); gpt-6.1-sol via the Codex account is the alternative but took 13–63 s

## «NO_REPLY» spoken aloud · 2026-10-25 (ambient 0.3.23)
The agent answered an unnamed utterance with OpenClaw's NO_REPLY sentinel (its own «not for me» decision, 2.9 s) and Butler read it out.
- [x] NO_REPLY → BrainSilent → the turn ends quietly with «Агент решил не отвечать» in the feed and outcome agent-silent; a detached task ending silent says nothing
- [ ] Live: watch how often the agent returns NO_REPLY to words the local gate accepted; if often, the gate and the agent disagree about addressing and the preamble should state the gate's verdict

## «Ай, Батлер, ты слышал?» unanswered · 2026-10-25 (ambient 0.3.24)
Audit 15:20–15:23: attention BUSY `mic-app` («Chrome / возможный Google Meet» holds the microphone), 221 owner-busy drops today; the call «Ай, Батлер, …» did not match explicit_address (only эй/слушай/привет/алло/а/ну were allowed before the name); 257 of 533 recognitions today came back empty.
- [x] explicit_address: more interjections and a vocative within the first three words («Ай, Батлер, …», «Так вот, Батлер, …»)
- [x] «я свободен» outranks mic-app / meeting / call-app busy for ten minutes (attention.free_until, shown in the snapshot)
- [x] asr-empty marks carry the loudness (dBFS) of the unrecognized speech; whisper no-speech threshold back to its default 0.6
- [ ] Live: why does Chrome hold the microphone (a Meet tab? a page with mic permission?) — ask the owner; measure asr-empty loudness to tell quiet speech from noise; Jabra input gain is 28 %

## Conclusions after a call · 2026-10-25 (ambient 0.3.25, DEC-068)
Owner: «Он всё должен записывать и делать выводы после звонка» (recording during calls stays: local spool, local text observations of both sides, raw deleted, nothing leaves the Mac).
- [x] `calls.py`: busy episodes from attention transitions (mic-app, meeting, call-app, phone, «я на звонке», other voice) → after 60 s quiet and ≥3 min → the local model turns the window's observations into topic, key points, decisions, follow-ups, open questions
- [x] Conclusions go to the feed («ИТОГИ ЗВОНКА»), to the vault via butler-remember (kind event), and Butler says one line when free («Созвон закончился, итоги готовы: …»); «итоги звонка» reads them aloud locally, never via the agent
- [ ] Live: after the next real call, check the feed line and the vault note; tune MIN_CALL / the prompt on real conclusions

## Meaningful acknowledgement, faster turns · 2026-10-25 (ambient 0.3.26)
Owner: «очень медленно отвечает … это „я посмотрю“ не зашивай автоматически, это должен быть осмысленный разговор … параллельно идёт исследование, но он должен быть поверхностно осмысленный».
- [x] `_brain_reply`: after 0.8 s of waiting the local model phrases the wait for THIS request (`ACK_PROMPT`/`ACK_SCHEMA`: one `ack` + up to three `progress` phrases, first person, no answer, no facts); spoken at 3 s (grace 3 s for the phrase), then every 10 s; `_phrase` rejects digits/markdown/long text; canned `BRAIN_FILLERS` only as fallback. Counters `brain_ack_local` / `brain_ack_unusable` / `brain_ack_failed`
- [x] `_look_and_veto` vetoes only its own verdict (`VISION_BUSY` = phone-at-ear, talking-to-person); a mic-app/call-app appearing during the look no longer cancels a ready answer (turn 19 lost a 3.7-s reply). Counter `look_ignored_desktop_busy`
- [x] `_judge`: a follow-up inside an open session with nobody else in the frame skips the local judge (`judge="session"`, saves 1.5–6 s); the agent's preamble now asks for NO_REPLY when words are clearly not for Butler
- [x] Tests: 4 new in test_attention (ack phrases, canned fallback, desktop busy during look, session skips judge); 523 OK; built, deployed, service restarted, panel not opened
- [ ] Live: check `voice.diagnostics()['counts']` for brain_ack_local vs unusable and the audited `brain_ms`; tune ACK_PROMPT on real phrases
- [ ] Open: agent replies still 12–15 s via claude-cli Sonnet (32k cached prompt, tools); local judge first token 6 s on 743 tokens (contention?) — now mostly bypassed; turns 17/20 left «running» in the audit

## MarkView control for Butler · 2026-10-25
Owner quoted Butler: «хук или MCP-сервер для MarkView ещё не сделали» — the server had been registered only for Claude Code and Codex.
- [x] `markview-control` added to `~/.openclaw/workspace-butler/config/mcporter.json`; verified `markview_control_guide` and `markview_windows` through mcporter from a process outside MarkView (socket discovery)
- [x] Section «MarkView projects» appended to Butler's AGENTS.md, CLAUDE.md and TOOLS.md: call pattern, the guide's safety rules (`by_user=true` only on Boris's word; prompts to MarkView agents only from Boris; never close his terminals)
- [ ] Live: ask Butler for the status of a project; he must list MarkView windows instead of saying there is no hook

## Conversational display · 2026-10-25 (ambient 0.3.27 → 0.4.0, core 0.12.0 → 0.13.0, feature butler-conversational-display)
Plan: /Users/boris/.claude/plans/wiggly-dreaming-stream.md (approved). Owner answers: git waived (DEC-003), Mermaid bundled (DEC-004), Mail.app-edited send implemented (DEC-005); implementation decisions DEC-006.
- [x] 0.3.27 hotfix: feed/header labels no longer stretch the window (compression resistance), window frame clamped to its screen on restore and save (owner: «диалог дичайше широкий», stored frame was 7075 pt)
- [x] display.py: card schema, history, visibility, actions, present_image; service commands display / ui-display-select / ui-display-action; ensure_panel; local_ui display+version; mcp butler_display; visual → card; brain preamble
- [x] panel.swift: Дисплей section (markdown text, zoom image, Mermaid WKWebView, AVKit video, email card with Mail.app button, history list, raise); assets mermaid.min.js + diagram.html; build_app copies Resources; layout test
- [x] mail: lib/mail.py open_reply / capture_outgoing / send_outgoing / card; butler-mail card / open-reply / reply --from-mail; core adapter --outgoing/--sha; core 0.13.0
- [x] agent instructions: «Дисплей» section in workspace AGENTS.md / CLAUDE.md / TOOLS.md
- [x] tests: test_display.py (10) + feature surface; core test_mail (+2) / test_mail_workspace (+2); ambient 533 OK, core 201 OK, panel feed, visual, brain, runtime; core test_mail / test_mail_workspace
- [x] versions, build (61 layout checks), deploy: ambient 0.4.0 running (ui-state version 0.4.0, Info.plist 0.4.0), core 0.13.0 running
- [ ] spec statuses in MarkView; live checks with the owner (a spoken «покажи список», a diagram, an email card + Mail.app draft + `reply N --from-mail`)

Owner mid-turn request 2026-10-25: the app shows its version (sidebar tagline «Личный помощник · v0.4.0», window subtitle, Info.plist CFBundleShortVersionString) — done in 0.4.0.

## Butler instructions: core + playbooks · 2026-10-25
Cause: OpenClaw injects at most 12 000 chars per bootstrap file (`bootstrapMaxChars` default); AGENTS.md had 48 505 → Butler saw 25 % (nothing after «Parallel/background work»), incl. MarkView, display, research, video, mail rules. Owner chose: rework into a short core.
- [x] backups: `backups/AGENTS.md.2026-10-25-pre-core`, `backups/CLAUDE.md.2026-10-25-pre-core`
- [x] long sections moved verbatim into `docs/` (background-work, clis, ingest-and-inbox, research-pipeline, news-video, butler-core, email, ambient-and-display, markview)
- [x] new core AGENTS.md (< 12 000 chars): hard rules + PATH/recall invariant, playbook index, essentials, Telegram, vault routing, people & projects, HTML task list, Todoist, memory, do-not, red lines; CLAUDE.md identical
- [x] fresh gateway session (OpenAI endpoint, key agent:butler:voice-check-20261025) listed the 7 MarkView windows in 14 s; the live voice session (122k tokens of «доступа нет» history) kept repeating itself → brain_session rotated to agent:butler:voice-20261025 in ~/.local/share/butler-ambient/config.json, service kickstarted. Telegram session still stale: owner sends /new there
- [ ] later: `openclaw doctor` for the butler agent after the next gateway restart (DEC-050) to confirm «0 % truncated»
Also 2026-10-25: Butler «не слышит» = meeting quiet mode from a Chrome tab holding the mic (Messenger call room) + input gain 29 % → raised to 86 %; owner chose manual meeting mode «available» (set via `preferences`); return to «auto» from the panel when the tab is closed.

## «Буфер заполнен» + display refused · 2026-10-25 19:50
- [x] display: agent's mcporter call used a bare JSON string (my example) → not parsed → generic «refused by policy» → Butler claimed «пауза визуального вывода». Fixed examples to `--args '<json>'` / key=value in docs/ambient-and-display.md and TOOLS.md; the exact documented call returned a shown card. Voice session rotated again → agent:butler:voice-20261025b.
- [x] (fixed in 0.4.1, see below) «буфер заполнен» = passive-archive raw spool at its 512 MiB cap (camera clips 489 MiB of 505; 1054 rows pending since 10:07); new raw media are not stored until analysis frees space; dialogue unaffected. Draining slowly (530 → 505 MiB in ~5 min). Fix needs the owner's approval: raise SPOOL_LIMIT (66 GB free) and/or smaller archive camera clips.
- [x] observation paused at 19:50:56 (`owner-paused`): the owner confirmed they did it themselves. Nothing to fix.

## Spool limit as a setting · 2026-10-25 20:10 (ambient 0.4.1)
Owner (in a Google Meet): «хотел бы чтоб все разговоры записывались». Answers: raise to 4 GB; «Сними паузу».
- [x] meeting mode back to «auto» (Butler silent in the Meet; detector: external-microphone-active)
- [x] observation resumed (`butler-ambient resume`, ~20:07) on the owner's word; Illinois all-party consent flagged to him
- [x] `Store(root, spool_limit_mb=…)` validated 64…32768, default 512 MiB unchanged; cli `run` passes config `spool_limit_mb`; test added; 534 tests OK; build; deploy; config `spool_limit_mb: 4096`; kickstart
- [x] verified: ui-state version 0.4.1, spool 514 of 4096 MB, all four sources active, new camera/mic/system-audio rows stored after 20:10:16, no buffer-full events after the restart
- Not recorded: 19:50:56–20:07 (owner pause) and ~20 s around the restart; one batch dropped at 20:09:59 (buffer full just before the fix).
- [ ] still open: archive camera clips are 97 % of the spool — consider smaller archive camera resolution (owner's decision)

## Recordings browser — spec only · 2026-10-25 20:25
Owner: «в апликации нет места … посмотреть записи и аудио, видео, картинки». Answers: do NOT keep this meeting's originals (conclusions are enough); write a MarkView spec.
- [x] feature `butler-recordings-browse-what-butler-captured-and-concluded` (exploring): REQ-001…006 (timeline, facts detail, media playback, preserve/delete, local-only visibility, gaps), Q-001 transcripts, Q-002 meeting originals retention, Q-003 sessions vs flat, Q-004 voice access; discussion note with the store inventory
- [ ] owner answers Q-001…Q-004 in MarkView Explore → then plan + implement

## Close the display feature in MarkView · 2026-10-25
Owner: «Почему до сих пор открыта фича?» → cause: MarkView sets implemented/verified only from git/GitHub; no repo here (DEC-003). Answer: «Архивируй сейчас».
- [x] ticked acceptance criteria backed by tests/live evidence (REQ-005 1–2, REQ-006 1,2,4,5, REQ-007 1,3, REQ-008 1,4,5, REQ-009 1–5, REQ-010 1–2, REQ-011 1–4); linked DEC-002/040/041/042 to the requirements; closing discussion note
- [x] feature archived (by_user)
- [ ] live-only, still open: real video playback, diagram from a spoken request, reply opened/edited in Mail.app

## Merge three dialogue features into one · 2026-10-25
Owner: «обратная связь и улучшения, turn taking и attention architecture — одно и то же, объединить». I recommended merging two and keeping feedback separate; the owner chose «Все три в одну».
Base: `butler-attention-architecture-knowing-whom-the-owner-is` (8 REQ approved, 9 DEC accepted); MarkView has no merge tool, nothing can be deleted → copy + archive.
- [x] rename the base + rewrite the idea to cover attention, turn-taking and learning from feedback
- [x] turn-taking → base: copy only what the base lacks (interruption details, hard stops of a committed turn, speech/meeting hysteresis) as approved REQs citing the source; copy turn-taking DEC-063 (still in force); REQ-036 and DEC-064/065 are superseded by base REQ-019/DEC-066 and DEC-063/065 → not copied, noted
- [x] feedback → base: FR-01…FR-18 as draft REQs (one behaviour each, criteria from AC-01…AC-24); open parameters that only the owner can settle → questions; the full design doc stays readable as a source reference
- [x] sources pointing to both archived documents; discussion notes in all three features
- [x] turn-taking REQs → superseded; archive turn-taking and feedback
- Result: base renamed «Butler conversation: attention, turn-taking and learning from feedback» (slug unchanged); 31 REQ (11 approved: 8 own + REQ-022/023/035 from turn-taking; 20 draft REQ-036…055 from feedback), 10 DEC (DEC-070 = old turn-taking DEC-063), Q-001…Q-005, SRC-001/002; readiness 59 % (drafts await the owner's review in MarkView). Turn-taking REQs superseded; both old features archived with discussion notes.
- [ ] owner: review draft REQ-036…055 and answer Q-001…Q-005 in MarkView Explore

## Vault: silent block on a report correction · 2026-10-26
Trigger: TG «run python3 inline script (heredoc) (agent) failed». Cause: after the 10th deep-research report (Claude Duet) butler improvised `vault.append()` of a correction onto the report; `policies/write.yaml` had no `append` rule for `Research/**`, so the catch-all `{kind: any} → block` fired, and that rule had no `reason` → `PolicyError: … blocked:` (empty). Report content is write-once by design (docs/research-pipeline.md), so this was policy working as written; all 22 historical blocks had an empty reason.
Owner decisions (AskUserQuestion): «Allow additive corrections» + «Sibling correction note» for the current report.
- [x] backups of policies/write.yaml, lib/vault.py, docs/research-pipeline.md (`*.bak-report-correction-2026-10-26`)
- [x] policy: `append` on `Research/AI Generated Research/**` allowed with `has_source_metadata` + `managed_by: ai-butler`; give the catch-all deny a readable `reason`
- [x] vault.append(): derive `managed_by` from the target's own frontmatter (caller value ignored), same guard pattern as delete()/move()
- [x] tests (real policy, tmp vault): append allowed on a managed report with source_metadata; blocked without source_metadata, on a non-managed file, outside Research/AI Generated Research/; edit on a report still blocked; block reason non-empty
- [x] docs/research-pipeline.md: replace «write-once» wording for reports with the exact correction call form (AGENTS.md/CLAUDE.md untouched: bootstrap cap)
- [x] sibling note `…-correction.md` for the Claude Duet report via vault.create (source_metadata=True), facts only from Butler's crawl of the safety article
- [x] verify: pytest, `decide` on the agent's exact call shape, one real core write; lesson in tasks/lessons.md
Review:
- policies/write.yaml: new `append` rule for `Research/AI Generated Research/**` (needs `has_source_metadata` + `managed_by: ai-butler`); catch-all deny now says «no rule allows this operation (default deny); see policies/write.yaml».
- lib/vault.py `append()`: `managed_by` comes from the target's frontmatter, a caller value is dropped. core path checked: the decision is made once in the calling process, `core_apply` then writes with `_force_allow`.
- tests/test_vault_report_correction.py (7, real policy, tmp vault) + tests/test_research_dedup.py: 27 passed, 1 skipped (ollama).
- Live: `decide` on 5 call shapes as expected; sibling note created (butler-core, audit 7c644ac0); the report itself is byte-identical.
- NOT done live: a real `vault.append` onto a real report (owner chose a sibling note for this one); the append path is proven by tests and `decide` only.
- My mistake: running tests/test_research_dedup.py as-is wrote two stub reports into the REAL vault (fixture did not patch `core_switched`). Removed both (exact paths, audit trail kept), index checked clean, real queue untouched; fixture fixed.

## Butler panel: icon, message box + dictation, history, image provenance, settings (approved 2026-10-26)
Plan: ~/.claude/plans/refactored-fluttering-badger.md · decisions: separate session `agent:butler:panel`; «где» = taken + from + file + sent; Ollama recovery first; fix ALL audited settings defects; «Модели по задачам» untouched.
- [x] 0. Ollama / analysis recovery — SKIPPED by the owner (2026-10-26 ~19:50: «I stopped it» on purpose). Diagnosis: Mac rebooted 11:54, both Ollama agents (brew :11434 + dialogue :11435) stopped 11:58:04–11:58:19, brew plist removed (backup `sh.brew.ollama.plist.before-attention`), brew log = 810k «address already in use» crash-loop lines (529 MB). Restore recipe if wanted: cp the .before-attention plist back + `python3 dialogue_server.py` in implementation/ambient-awareness. CONSEQUENCES: observations stay stale (last 11:57) → history must show «анализ недоступен»; verify history on existing data; DO NOT run deploy.py as-is (it bootstraps the Ollama agents) — use a narrow install.
- [x] 1. «Нет связи»: keep last state, 3-failure threshold, ui-state timeout 8 s, panel.log, service handler logs tracebacks — DONE 2026-10-26. Panel: `failureStreak`/`lastGoodState`, subtitle «данные от HH:MM:SS» while < 3 failures, `ui-state` timeout 3 → 8 s, bounded `~/.local/share/butler-ambient/panel.log` (command name + failure class only, never arguments; stderr only for non-`ui-send*`/`ui-dictate*` commands). Service: `Handler._reply` swallows a vanished client, handler errors log command + exception class + 4 `file:line` frames (never the message). Evidence: 7 new native checks (first/second failed poll keep state, third shows the banner, answer resets), `tests/test_handler_errors.py` 4/4, 71/71 layout checks. Installed 0.7.5 (wheel + panel binary + Butler.app via `build_app.install`, NOT deploy.py); service kickstarted (pid 70292), panel relaunched by the service. STILL TO WATCH: panel.log / service log over a few minutes at the end (live «no storm» proof).
- [x] 2. Icon: system rendition in Dock (fallback make_icon.py), live Dock capture, layout check — DONE 2026-10-26. `applicationIcon()` = `NSWorkspace.shared.icon(forFile:)` of the bundle (raw `Butler.icns` only as fallback); raw file is full-bleed (corner alpha 255, body 1.0), system rendition measures corner 0 / centre 255 / body 0.84 = identical to Mail.app. New check `icon-of-installed-bundle-is-a-standard-squircle`. Live Dock capture (scratchpad `dock-after.png`): Butler tile is the same size and rounded like Wispr Flow / Mail. No «before» capture was taken. `make_icon.py` fallback NOT needed; `ButlerAwareness.app` untouched.
- NOTE: the full suite (610 tests) shows 3 failures that are PRE-EXISTING and not from this task: `test_dialogue` calls `Dialogue.reaction()` which does not exist in the (untracked) `dialogue.py` yet, plus 2× `test_attention` (delayed reaction / status question) in the owner's uncommitted attention work. Verified: they fail identically with the original `service.py`; `dialogue.py` is byte-identical to the pre-work installed copy; I have not edited `dialogue.py`/`attention.py`. Left alone on purpose — report to the owner at the end.
- [x] 3. Дисплей message box + dictation — DONE 2026-10-26 (installed 0.7.5; version bump to 0.8.0 is step 7). Service: `panel_chat.py` (own session `agent:butler:panel`, memory-only thread, 1 worker, NO_REPLY → «без ответа», agent failure → readable error, no local fallback), `brain.ask(speech=False)` keeps markdown, `dictation.py` (idle/listening/done/failed; 2 s silence, 30 s nothing heard, 8 s stop grace, 120 s total, ≤4000 chars; memory only), `Listening` claims finished utterances while dictating (no transcript revision with text, no feedback episode, no `last_heard`, no event text, no voice routing, no Smart Turn / unfinished-thought wait), commands `ui-send-text`, `ui-panel-chat-clear`, `ui-dictate`; `ui-state` publishes `panel_chat` + `dictation`. Panel: Дисплей = «Разговор» thread (markdown answers, who/when, «Очистить») + compact «История показов» + card viewer + composer (Return sends, Shift/Option+Return newline, IME-safe, «Отправить», «Диктовать»); dictated text is APPENDED to the field for review, never sent by itself; «Диалог» removed from the sidebar (`Section.visible`, stored «dialogue» opens Дисплей), its device controls / pause / availability / meeting state / «Правила…» / «Отчёт за неделю…» moved to «Голос и язык» (two-column), page code stays. Evidence: 50 new Python tests (`test_panel_chat` 24 + `test_dictation` 26; mutation checks on both, all detected) — full suite 660 tests, only the 3 PRE-EXISTING failures; native layout 104/104 (send/empty/refused/no-connection, Return vs Shift+Return, markdown thread, dictation start/stop/insert-once/failed/empty, hidden-page has no stranded controls, sidebar 8 rows). Two real defects found by LOOKING at the rendered PNGs (checks had passed): renderer assigned after first render (raw markdown shown) and stamp labels truncated / history list overlapping (conflicting height constraints) — fixed + checks added. LIVE: service kickstarted (pid 80996), panel relaunched by the service, binary hash == build; `ui-state` carries `panel_chat`/`dictation`; typed test message answered «Принято.» in <5 s; `agent:butler:panel` session created, Telegram session `updatedAt` UNCHANGED (1793055976886) → nothing delivered to Telegram (gateway `openai-http` hard-codes `deliver:false`); `ui-dictate` start/stop works live, empty dictation ends with «Ничего не распознано». NOT proven (needs the owner at the mic): spoken dictation with real speech. Backup of the previous install: `~/.openclaw/workspace-butler/backups/ambient-pre-panel-work-2026-10-26/installed-after-step2/`.
- [x] 4. Наблюдения «Сейчас | История» — DONE 2026-10-26 (installed 0.7.5). Service: `observation_browser.py` + `ui-observations {day,source,empty,offset,limit≤200}` (exact-key validation; America/Chicago days incl. DST; days list newest-first with counts, today always listed; empty rows hidden by default; gap events merged into runs per source+reason (capture-gap 5 s, others 120 s), open events run to «now», clipped per day; per-day coverage by reason; analysis state {last_at, pending, stalled}; READ-ONLY — no `expire()`, never deletes; key-frame path only when not paused and the file exists; owner corrections applied; facts only, no media, no transcripts; not on the MCP surface). `ui-state.recent` now = latest 8 INFORMATIVE rows (44% of stored rows have no facts) + `analysis`. Panel: segmented «Сейчас | История» (mode remembered); history = ◀ day ▶ picker with counts, source popup, «Показать пустые и пропуски», coverage summary, stalled-analysis banner, list (time · source · conclusion; gaps amber with ⚠), detail pane (facts with confidence, owner-confirmed identity, original state, key frame), «Показать ещё» paging, «Обновить», stale responses ignored, no-connection keeps the list. 16 gap reasons labelled from the project's own wording (all 15 reasons present in the live store covered). Evidence: 23 new Python tests (`test_observation_browser`, 7 mutation checks all detected); suite 683 tests, only the 3 PRE-EXISTING failures; native layout 134/134 (30 new); rendered PNGs reviewed. LIVE: `ui-observations` vs raw SQLite on the real 270 MB DB for 5 days — informative/empty counts MATCH exactly (e.g. 10-25: 6544/6451), 0.2–0.65 s per call incl. process start; live analysis state = stalled, pending 45 223 (Ollama off by the owner's choice), last conclusion 11:57. Real defect found in my own verification: the first compile failed and `build_app` re-packaged the OLD binary — the unchanged check count (104) exposed it; chain compile → bundle → test with `&&`. NOT done here: MarkView spec scope note (step 7), preserve/delete from history (spec Q-001/Q-002 stay «no»), auto-refresh of the history tab (manual «Обновить»).
- [x] 5. Изображения provenance — DONE 2026-10-26 (installed 0.7.5). Service (`visual.py`): `visual_artifacts` gains `origin_kind` (camera | screen | my-file | generated) and `place` (camera device name from `inputs.camera_name` with a plain «камера» fallback; «экран (первый дисплей)» because `screenshot.swift` captures `displays.first`; the folder of a found file; the model of a generated image), written at creation, ALTER + back-fill for older rows (idempotent). The local view no longer overwrites `source` with a media id/path (old visual.py:139); each image carries `sent` = sent(at) | uncertain | not-sent | not-requested — only the FIRST image of a request can be «sent» because `_deliver` sends only that one; the receipt is never exposed. `place` is dropped on a pause together with `path` (local_ui.py); the MCP `results()` surface is unchanged (no place/origin/sent/path). Panel: popup titles «N. Снимок камеры · dd.MM HH:mm · отправлено», details block under the picture (what it is / Откуда / Снято|Файл изменён|Создано / Файл: path / Отправка / description or request — the English «Generated locally with…» caption is shown as «Запрос: …»), choosing in the popup updates the details at once, new «Показать в Finder» button (disabled when the file is gone or paused; test mode records instead of opening Finder), fixed dd.MM.yyyy HH:mm:ss stamps (the system locale printed «Oct 26, 2026 at 8:00:00 PM»). Evidence: 10 new Python tests (camera/screen/found/generated origin, only-first-sent + receipt private, uncertain/not-sent, pause hides folder, MCP clean, back-fill + idempotent) — 10 mutations all detected; suite 693 tests, only the 3 PRE-EXISTING failures; native layout 145/145 (11 new), also under TZ=Asia/Tokyo; PNGs reviewed (found and fixed the English date format). LIVE: migration applied (columns present after restart), `ui-state.visual` serves, panel.log and service log clean; live gallery has 0 artifacts. NOT verified live: real camera/screen/generated images and the Telegram «sent» line — that needs the owner to request a snapshot (it captures the camera/screen), so I did not trigger one. Not added: Telegram/browser images from `~/.openclaw/media`; key-frames as «Изображения».
- [x] 6. Settings defects ×10 — DONE 2026-10-26 (installed 0.7.5). (1) menu split «Настройки…» / «Диагностика…» (status menu + app menu; Diagnostics used to open Компоненты). (2) `components.update` no longer answers «saved» for a read-only or unchanged row (`saved:false`, reason read-only|unchanged, message); panel disables «Сохранить компонент» for rows without model_key/cli_key and says «Только для просмотра». (3) `voice-select` is an RPC handled with the running service's own store (profile validated); the CLI no longer opens a second Store on the live DB. (4) owner/guest setup: the service returns its refusal sentence (`queued:false,message`), the panel keeps it on screen until the setup stage changes or 15 s pass, new «Отменить регистрацию» button (enabled only while authenticating/recording/validating) → `ui-owner-setup-cancel`. (5) archive checkbox shows the owner's choice (`archive.preference`), «(на паузе)» is appended when paused. (6) dialogue-model readiness and validation probe port 11435 (`LocalAnalyzer(..., dialogue=True)`), row label says 11435. (7) «Прослушать» / «Выбрать голос» / «Применить язык» / «Применить устройства» report success or failure. (8) `ui-schedule-control` gets a 60 s panel timeout (was 15 s vs up to 3×12 s of CLI calls) and a finished job shows «выполнено» (live cron state carries only `ok`×15 and `error`×5; the panel mapped only «error»). (9) the diagnostics clock is its own label and the text lives in `StableTextField` (written only when it changed; write counter). (10) the Pause menu item says what it will do («Поставить на паузу» / «Продолжить») and `toggle()` reads a fresh `ui-state` before choosing pause or resume. Evidence: 12 new Python tests (`test_settings_fixes`), 10 mutations caught (one survivor found and fixed: the handler-side voice validation); suite 705 tests, only the 3 PRE-EXISTING failures; native layout 186/186 (41 new) and the same under two time zones earlier; 15 Swift mutations all caught after one test gap fixed (menu wiring was not clicked); rendered PNGs reviewed (owner-setup row, live diagnostics). LIVE: `ui-components-update {id:native-camera}` → saved:false/read-only; `ui-guest-setup ""` → queued:false + sentence; dialogue row = 11435; `archive.preference` served; schedules report ok×12; `voice-select baritone` (the owner's CURRENT profile, voice already enabled) went through the service and left `voice_profile`/`voice_enabled` unchanged; panel.log and service log clean. NOT verified live: (9) that text selection now survives on the real Diagnostics page — a headless experiment could not reproduce the symptom (no run loop), so this is fixed by construction and the owner should try selecting text there; owner voice enrolment (would open the macOS auth dialog), schedule stop (would stop real jobs), the panel UI itself (no GUI automation; the owner's screen is not captured).
- [x] 7. Housekeeping — DONE 2026-10-26. Version 0.7.5 → 0.8.0 (`__init__.py`; wheel, app bundle and Info.plist rebuilt, installed, service reports 0.8.0, `CFBundleShortVersionString` 0.8.0); README sidebar list + panel chat/history/provenance paragraph; CHANGELOG 0.8.0; `docs/Butler-Architecture-v2.md` note under «Текст на Mac» (panel input works through the gateway session, not the unbuilt reflexd); `tasks/lessons.md` L-2026-10-26-4…12; memory `project_butler_panel_0_8_0.md` + MEMORY.md index; backups `installed-after-step5/`, `installed-after-step6/`. MarkView (feature `butler-recordings-browse-what-butler-captured-and-concluded`, via the tools, nothing hand-edited): ticked only evidenced criteria — REQ-001 #2 (day picker; live counts matched SQLite for 5 days) and #5 (paged; 14 110 rows of 2026-10-25 read in 71 pages through the real command, 0.2–0.65 s per call); REQ-002 #2, #3, #4; REQ-006 #1 (live: the 2026-10-25 owner pause appears as ONE gap 19:50:56→20:06:57, labelled «пауза») and #3 (none of 1 115 gap rows carries an id, facts or frame). NOT ticked and said so in the discussion note: REQ-001 #1 (no «Записи» entry — it is «Наблюдения → История»), #3 (one source popup, not four toggles), #4 (no time range or badges per row); REQ-002 #1 (facts are listed with their kind, not grouped); REQ-006 #2 (labels «сервис остановлен» / «анализ не успел» instead of «перезапуск» / «не проанализировано»). REQ-003/004/005 untouched; Q-001…Q-004 stay open for the owner; feature status unchanged (archive only on the owner's word). Final checks: full suite 705 tests, only the 3 PRE-EXISTING failures; native layout 186/186 on the 0.8.0 bundle; service running since 21:00:22, `logs/service.log` empty, `panel.log` absent (the panel creates it lazily on its first 3-failure streak, so absent = none) over the minutes after relaunch. CORRECTION to earlier Step 5/6 evidence: those «service log clean» lines grepped `~/.local/share/butler-ambient/service.log`, which does not exist (the real file is `logs/service.log`, truncated at every start), so they proved nothing; the `panel.log` lines were valid only in the lazy-creation sense above. The 0.8.0 start is verified against the right path.

### Review (panel work 2026-10-26)
- Done and installed: icon (system rendition), Display message box + «Диктовать», hidden «Диалог», Observations «Сейчас | История», Image provenance, ten settings defects, connection reliability, 0.8.0.
- Honest limits: spoken dictation, camera/screen provenance and the Telegram «sent» line, text selection on Diagnostics (by construction only), owner voice enrolment and schedule stop were NOT exercised live; the panel was checked headless (186 native checks, rendered PNGs) and through data/CLI checks, not by watching the real window.
- Open for the owner: Ollama stays off (their choice) so observations are stale since 11:57 and ~45k originals will expire into «удалено без анализа»; typed text needs no voice verification; panel thread is in memory only; `butler_display` cards are unavailable for typed turns; Telegram/browser images from `~/.openclaw/media` are not in «Изображения»; Observations history refreshes only by hand; leftover Task A items (stale `awaiting_approval` ops 21fbb1/40dc38/c1ea89, first scheduled proof run 2026-10-27 05:00 CT, the «🎬 Выпуск задеплоен» notice never sent); 3 pre-existing failing tests belong to the uncommitted dialogue/attention work; the `codesign --verify` warning is pre-existing.


## Panel follow-up messages + `sessions_yield` noise (found 2026-10-26 21:39, PROPOSED — awaiting the owner's approval, nothing implemented)
Evidence: panel session `agent:butler:panel` runs on claude-cli/claude-sonnet-5 (brain.py `DEFAULT_MODEL_OVERRIDE`, a voice-latency choice inherited by the panel). Owner's turn 21:39:29 → agent spawned sub-agent `disk_usage_scan` (21:39:19), called `sessions_yield` (21:39:23) → «No session context» (OpenClaw loopback tool set has no sessionId/onYield) → narrated that error. Sub-agent finished ok at 21:44:23 (303 s), announced to the panel session at 21:45:05; the agent answered («Диск заполнен на 88,4%…») and the display card «Диск Mac Studio: занято 88,4%» was created (`shown:true`, so `display` was NOT refused). The panel thread still holds only the first reply: late turns are not tied to any request of ours.
- [ ] A. panel_chat follows the session: OpenClaw `GET /sessions/agent:butler:panel/history` (SSE, polling fallback) → append assistant text produced outside our own turns as «Butler · фоновая задача»; skip tool results/empty rows; dedupe against the streamed turn; keep the privacy rules (memory only, never logged). Verify the gateway token's scope for `chat.history` first. Test with a real spawn+announce request, not a one-word one.
- [ ] B. Stop the `sessions_yield` noise: EITHER deny `sessions_yield` for provider `claude-cli` only in `openclaw.json` (`tools.byProvider`, config edit + backup, codex keeps it), OR one preamble line for panel/voice turns («sessions_yield недоступен: после sessions_spawn просто закончи ход, результат придёт следующим сообщением»). Preamble is cheaper but a workaround; the config deny is the root-cause-level option inside our own config. OpenClaw's code is not touched.
- [ ] C. Owner's decision: keep Sonnet 5 via claude-cli for the panel (2–3 s, as voice) or use butler's own gpt-6.1-sol/Codex (13–63 s per reply, the agent Telegram uses).

## Butler Display: buttons, visual layer, follow-ups, native model (approved 2026-10-26; plan: ~/.claude/plans/refactored-fluttering-badger.md)
Decisions: buttons = reply + link + «Показать в Finder» (no approval buttons); card visibility rule unchanged; panel on the agent's own gpt-6.1-sol (Codex); voice stays on Sonnet 5; NO API anywhere; drawing from NON-addressed speech NOT built. Backups: `~/.openclaw/workspace-butler/backups/ambient-pre-panel-work-2026-10-26/installed-after-0.8.0/`.
- [x] 1a. Session follower: late assistant messages of `agent:butler:panel` reach the thread (`session_follow.py`, `GET /sessions/<key>/history`). Evidence: 20 tests (`tests/test_session_follow.py`), 18 mutations all caught (`scratchpad/py_mutations.out`); LIVE (installed 2026-10-26 22:02): `openclaw agent --session-key agent:butler:panel --message … ` (no --deliver) produced a turn nobody held open → thread row «Butler · фоновая задача» exactly once (follow counts: followups 1, failures 0); `ui-panel-chat-clear` → 0 rows and cursor None after 14 s, nothing resurrected. A FAILED turn leaves the cursor so a late answer still surfaces (tested).
- [x] 1b. Panel on the native model (`panel_model_override`, default "" = no model header). Evidence: sessions.json `agent:butler:panel` went `claude-cli/claude-sonnet-5` → `openai-codex/gpt-6.1-sol` on the SAME session id after one live turn (no fresh key needed); voice session untouched (`brain_model_override` default); test `PanelModelTests`.
- [x] 1c-a. No-API audit helper `python -m butler_ambient.provider_audit` (8 tests, 6 mutations caught). Live: 4 days = 770 openai-codex + 214 claude-cli + 138 delivery-mirror; 14 days = 1298 / 214 / 138; every row allowed, 0 API-billed.
- [ ] 1c-b. (needs the owner's separate OK, config edit with backup) remove the inert `anthropic-api` profile from `openclaw.json` + `auth.order.anthropic`
- [x] 2. Buttons on cards (installed 2026-10-26 22:29). Server: `display.py` `buttons` (reply/link/reveal, ≤6, unique labels, per-kind exact fields, link scheme http/https/mailto + host, reveal = existing path under HOME, no hidden part, symlinks resolved), `CardRefused` reasons returned to the agent (field names only; gate refusal stays opaque), snapshot strips address/path (panel gets id/label/kind/hint/used/chosen), single-use replies with `locked`, `PanelChat.send(text, context=…)` (hidden card context, never shown/logged). Panel: one shared button column under every card kind (icons, tooltips, truncation, in-place used/chosen). Evidence: Python 769 tests (3 pre-existing failures only); `tests/test_display_buttons.py` 36 tests + 40/40 mutations caught; native 200/200 at install time (now 231) + Swift mutations (see L-17 note under Step 3: re-run in the bundle); PNGs reviewed (`butler-display-buttons*.png`). BUG found by tests and fixed: `except CardError as error` unbound the JSON-RPC `error` name in mcp.py. NOT verified live: a real card + click (needs the owner's open dialogue lease; the gate is not bypassed).
- [x] 3. Visual layer (installed 2026-10-26 23:27 as 0.9.0): (3a) live canvas `replaces`, (3b) captions + diagram zoom, (3c) 11 tested Mermaid templates, (3d) agent instructions, (3e) `svg` kind. NOT verified live: the agent actually drawing / obeying the playbook, a real card with buttons (needs the owner's open dialogue lease; I never raise the owner's window).
  - 3a `display.present(replaces=<id>)`: same card, same row, new content, `rev`+1, status/buttons/choice reset, window raised only if the owner was not already on that card; unknown/invalid target = `CardRefused` and nothing changes; any kind can replace any kind; MCP passes `replaced`. Panel follows by `rev` (history row marked ↻, selection kept, no section jump, same rev not rebuilt). Evidence: `tests/test_display_canvas.py` 16 tests; 13/13 Python mutations caught (1 fixture flaw found and fixed: clock never advanced); 7/7 Swift mutations caught.
  - 3b optional `markdown` caption (≤2000, trimmed, `invalid caption`) on image and diagram cards (video/email still refuse markdown), bounded scrolling box (96 pt), WKWebView pinch zoom with reset per card. 6/6 Python + 7/7 Swift mutations caught (1 survivor = empty-string guard, test added).
  - 3c `butler_ambient/assets/diagram_templates.json` (architecture, layers, pipeline, c4-context, sequence, state, er, timeline, bars, quadrant, mindmap) shipped as an app-bundle resource; `diagram_templates.py` generates the agent playbook and `--check` compares an installed copy. EVERY template is rendered in the real bundled Mermaid inside the real WKWebView by `--test-layout` (measured SVG, no "Syntax error", PNG per template reviewed by eye) plus 3 negative controls (broken syntax → message + source; `architecture-beta` → error not blank; page recovers). FOUND BY RENDERING: 3 of my first 11 templates did not parse (unquoted Cyrillic in ER labels, xychart categories, quadrant axes/points) and C4 was unreadable; fixed and the rules written into the playbook. Shared theme (`diagram.html`) now carries cluster/edge-label/colour-scale colours so every agent diagram matches the console. Tests: `test_diagram_templates.py` 14; 15/15 mutations caught (1 gap found: SUPPORTED not tied to the bundle, fixed).
  - 3d Agent instructions (backups = `installed-after-0.8.0/workspace-butler/`, verified byte-equal to live before editing): `docs/ambient-and-display.md` «Дисплей Butler» rewritten (when to show, one canvas per topic, buttons instead of asking, captions, call examples, tool answers); new `docs/display-diagrams.md` generated from the templates (`--check` passes); `AGENTS.md` line 37 widened, `CLAUDE.md` now byte-identical to `AGENTS.md` (DEC-075 drift closed; 11 458 chars, cap 12 000); `panel_preamble` no longer says the display is unavailable (5 contract tests, 5/5 mutations caught). Every JSON example in the installed playbook passes the real validator.
  - 3e `svg` card kind (drawings beyond Mermaid). Service: `svg_clean.py` is an allow-list sanitizer (XML parse, DOCTYPE/ENTITY refused first, 16 element names, attribute allow-list without style/class/href/on*, only local `url(#id)`, text only in text/tspan/title/desc, viewBox required, root width/height dropped, caps 60 000 chars / 600 elements / depth 12; re-serialised from the tree, idempotent); refusal reasons name the rule only. `display.py` wiring (`kind: svg`, caption, exclusive fields, `Card refused: svg: …`). Panel: `svgDisplayView` loads the page with JavaScript off, a `default-src 'none'; style-src 'unsafe-inline'; img-src data:` CSP meta, non-persistent data store, navigation limited to its own page load, pinch zoom, caption + buttons, «Рисунок недоступен.» when empty. The playbook example (`assets/drawing_example.svg`, shipped in the bundle) is the same drawing the tests clean and render.
    - Evidence: `test_svg_clean.py` 28 (REFUSED corpus 18, INERT corpus 7 re-parsed structurally) + 8 card tests; 30/30 sanitizer mutants and all wiring mutants caught. Native 254 checks, 0 failed, including: hostile drawing (script, onload, onclick, image fetch) next to controls (the payload DOES run in an unrestricted view; the app can still script the page; a loosened policy DOES make the page fetch from a loopback listener inside the test) so "did not run / did not fetch" are observations; a real navigation attempt is refused while an unrestricted view's reaches the listener; the sanitizer's 7 "markup as words" outputs go through the real HTML parser and stay text (element counts equal, no dangerous kinds; control: a real `<image>` IS seen by the same query); default colours readable; zoom reset per card; the playbook example renders (PNG reviewed). Swift mutation run inside the bundle with a control: 15 of 16 mutants caught (the control survives, as it must); the one survivor, "zoom kept across cards", was equivalent: a new page load already resets the scale, so the explicit reset was redundant and I deleted it (the new zoom check stays and passes).
    - Finding while testing: WebKit's parser drops `<script>` elements and `on*` attributes by itself when JavaScript is off (counts 0,0 vs 1,1 in an unrestricted view), but keeps `<image>`; so the DOM query cannot prove those two, the behavioural "did not run" check does.
  - Full suite: 833 tests, only the 3 known pre-existing failures (before 3e it was 793).
  - LESSON L-2026-10-26-17: a mutation harness needs a control run and the real test environment (bare binary outside the bundle made every diagram check "caught"). Re-run inside the bundle with a control: the canvas set (7), the caption set (7) and the Step 2 button set (recovered from the transcript; 18 + 2 re-anchored). That re-run found one real gap in Step 2 (an already-answered card painted live buttons until the next 3 s poll; check `display-answered-card-has-no-live-buttons-on-first-paint` added) and one redundant line (button column compression priority, removed). Remaining survivors are equivalent: a button title that `applyDisplayActionStates` always overwrites. The Step 2 "16/16 caught" figure above was measured with the old harness and is superseded by this re-run. Native checks now 231.
  - Install (narrow path, backup first: `backups/ambient-pre-panel-work-2026-10-26/installed-after-display-step2/` = installed code + panel + Butler.app + config, `diff -rq` equal to the live state before install; doc backups in `step3-pre-svg-doc/`): wheel built (contains svg_clean, session_follow, provider_audit, diagram_templates, assets/*.json, drawing_example.svg; byte-equal to the tree, no tests), `uv pip install --reinstall`, panel binary copied, `build_app.install`, `launchctl kickstart -k`. Verified after: `python -I` from `/` imports 0.9.0 from site-packages; app Info.plist 0.9.0 and its binary == native panel; `ui-state` version 0.9.0, enabled, `display.cards: 0`; panel + service processes up; `launcher-error.log` unchanged (244 B, 11:29); `panel.log` absent (no command failures); `service.log` is empty (0 B, so it is NOT evidence, `ui-state` is). Offline on the installed package: kinds include svg, schema has svg/replaces/buttons/markdown, the bundled example cleans (1 499 chars), hostile drawings refused with rule names, 11 templates.
- [x] 4. Housekeeping (2026-10-26): 0.9.0 bump, CHANGELOG, README display paragraph, lessons L-2026-10-26-18/19, memory `project_butler_display_0_9_0.md` + MEMORY.md pointer, MarkView `butler-conversational-display` (archived by the owner; status untouched): DEC-043 accepted (owner's choice), DEC-044/045/046 proposed, REQ-012..017 draft with only evidenced criteria ticked (12: 1-5, 13: 1-4, 14: 1-4, 15: 1-5, 16: 1-3, 17: 1,2,4; every "Live:" criterion and REQ-017 #3 stay open), discussion note. No separate architecture note: the README paragraph is the record and `docs/Butler-Architecture-v2.md` is the owner's document with uncommitted edits (not touched). Latest provider audit (4 days, 65 session files): 705 openai-codex gpt-6.1-sol, 74 openai-codex gpt-5.5, 214 claude-cli, 138 delivery-mirror, 0 other; "only subscription providers", exit 0.
- Open for the owner: (1) try it live: ask the panel for an architecture picture with options, click a reply button, ask for a drawing; (2) remove the inert `anthropic-api` profile from `openclaw.json` (backup first); (3) P1/P2 from the sessions_yield finding: tell the panel agent never to promise a later answer, and make `butler-dispatch` completions wake the originating session; (4) Diagnostics = everything running (own plan, not started); (5) companion mode (DEC-045) only with its own opt-in; (6) Task A leftovers (stale ops 21fbb1/40dc38/c1ea89; proof run 2026-10-27 05:00 CT; Telegram «Выпуск задеплоен» never sent); MarkView Q-001..Q-004.

### Task E (owner, 2026-10-26 23:5x): "Не очищай дисплей просто так, если не нужно заменять" — APPROVED by the owner's answers
Finding: `service._invalidate` closes the owner session on ANY loss of the private lease (`close_session = clear_hearing or (not dialogue_gate.allowed and not preserve_dialogue)`) and then `display.clear(reason)`; `Display.snapshot` also hides every card while `voice_gate.permits()` is false. Since the 0.9.0 restart (23:27) the gate dropped 11+ times (3–18 s each, one 8 min; reason `permission-paused`, participant check `unverified-presence`), so the cards the owner had (1 text card with a «Показать в Finder» click, which worked) were cleared (`ui-state` counts `cleared: 1`, `cleared_reason: permission-paused`). My own restart for the install clears too (`service-stopped`, memory-only history, REQ-011).
Owner's choices (AskUserQuestion): on a brief drop **always show** (no hiding, no clearing; informed that mail and other private cards then stay on screen if someone else sits at the Mac); the history ends **only at a real close** (no idle timer).
- [x] 1. `service._invalidate`: clear the display only for the reasons that also end hearing (owner-paused, consent-revoked, settings-change, service-stopped, owner enrollment/reference); a lease loss alone keeps the cards.
- [x] 2. `Display.snapshot`: stop withholding cards when `dialogue_allowed` is false (drop the parameter; keep `hidden: None` in the contract). Unchanged: NEW cards still need the dialogue lease (`display` command refuses opaquely); image/video paths are withheld while recording is paused (owner pause, which also clears).
- [x] 3. Tests: soft reasons (`permission-paused`, `stale-participant-check`, `participant-check-gap`) keep history and current card; hard reasons still clear; snapshot with the lease down still lists cards and buttons; new card refused without the lease (command level). Mutation-test (restore clear on soft reason; restore hiding).
- [x] 4. Docs: display.py docstrings, `docs/ambient-and-display.md` line about visibility (backup first), README/CHANGELOG as 0.9.1, MarkView DEC (owner's choice) + note that REQ-010/REQ-011 text no longer matches and needs the owner's re-approval (I do not edit approved requirements).
- [x] 5. 0.9.1: full Python suite + native suite, narrow install (backup first), verify `ui-state` version, then tell the owner the install restart clears the in-memory display once.
Result (2026-10-27 00:1x): installed as 0.9.1 (backup `installed-after-0.9.0`, diff-verified before install; doc backup `step3-pre-display-keep-doc`). Tests: display tests 60 → 62 (two new tests cover 5 soft + 6 hard reasons; two old hide-tests rewritten), buttons/blink/replace cases; written first and seen RED on behaviour (7 failures + 1 error) before the fix; mutation: 6/6 service mutants and 1/1 local_ui mutant caught with a clean control; full Python suite 835 with only the 3 known failures; native 254/254 (bundle rebuilt at 0.9.1). Live after install: `ui-state` 0.9.1, enabled, `launcher-error.log` unchanged (244 B), `panel.log` absent. NOT yet verified live: a card surviving a real gate blink (needs a card; ask the owner to have the bot draw one and watch `cleared_reason` stay empty). Evidence found on the way that the 0.9.0 features work live: counts before the restart `svg: 2, button-reply: 1, button-reveal: 1, replaced: 1, text: 1` (the bot drew svg cards, the owner clicked reply and «Показать в Finder», a card was replaced in place). The install restart wiped the one card on screen (the owner chose «Сейчас»).
Not changed (owner did not ask; mention): hiding only when ANOTHER person is detected (vs. "owner not recognised") would restore the privacy benefit without the flicker — a possible later refinement.

### Task F (owner, 2026-10-27 01:0x): "Убери все приватные фичи. Показывай все всегда" — the display shows everything always
Trigger: the owner asked the panel for a GitHub-Actions chart; the agent's `butler_display` call came back "Display unavailable or the card was refused by policy." (the earlier two svg cards at 00:2x had worked) and the bot answered with text bars. Cause (read from the panel session transcript + `ui-state`): the `display` command refuses a NEW card unless `voice_gate.permits()`; the private session was closed (participant check `unverified-presence`, attention `busy` / `other-face` flapping at 01:01–01:03, one minute after my 00:57 restart). Owner's decision, twice in a row: no private gating for the display.
Scope (display only; recording/consent/pause gates, the gallery «Изображения» and the dialogue feed are NOT touched):
- [x] 1. `service.py` `display` command: drop the `voice_gate.permits` refusal (a new card is shown whatever the state of the private session).
- [x] 2. `Display.snapshot`: no more withholding of image/video paths while recording is paused (drop `recording_allowed`); a missing file still shows «unavailable: missing». `hidden` stays `None` in the payload.
- [x] 3. Keep: history clears only at a real close (DEC-047; owner pause, consent revoked, settings change, enrollment, stop). Keep: card validation (paths, schemes, svg cleaning, buttons) is not a privacy feature, it is safety.
- [x] 4. Tests first (red for the right reason), mutation tests; full Python suite; native bundle rebuilt at 0.9.2 and run.
- [x] 5. Docs: display.py docstrings, MCP description, `docs/ambient-and-display.md` (backup first), CHANGELOG/README 0.9.2, MarkView DEC-048 (owner's instruction; supersedes the gate parts of REQ-010 and DEC-042), memory, lesson.
- [x] 6. Install 0.9.2 (read `ui-state` display cards first; restart wipes memory-only history), verify, report. Consequence to state: any agent run (Telegram, cron) can now put cards, mail cards included, on the owner's screen regardless of who is present.
Result (2026-10-27 01:2x): installed as 0.9.2 (backup `installed-after-0.9.1`, diff-verified; doc backup `step3-pre-show-always-doc`). Tests written first and seen RED on behaviour (card refused, media replaced by a placeholder); mutation: 2 gate mutants + 2 ui mutants + 1 media mutant caught, clean controls; full Python suite 836 with only the 3 known failures; native 254/254 at 0.9.2. Live after install: service and app 0.9.2, `launcher-error.log` unchanged, 0 cards (restart wiped nothing: checked first); with `dialogue_allowed: False` and attention `other-face` the `display` command now answers a card-level reason (`invalid markdown`, a deliberately malformed probe that shows nothing and raises no window) instead of the gate error. NOT verified live: a real chart card appearing on the owner's screen (needs the owner to ask again; I do not raise their window). MarkView DEC-048 accepted (owner's instruction); REQ-010 and the creation-gate part of DEC-042 are now out of date and need the owner's re-approval.
Why the owner kept hitting this: the private session depends on camera/voice verification, which was closed at the moment (restart 1 min before + another face in view); every typed panel request was then answered in text. Not touched: the participant checks themselves, the recording/consent gates, camera preview, gallery.

### NEW REQUEST (owner, 2026-10-26, mid-work): Diagnostics = everything that is running
Owner's words (translated): in Diagnostics they want to SEE every project, service and process that runs (what Butler started and what runs on its own), be able to GO to each one and read its LOGS, "and everything else".
- [ ] Not started. It is a new feature (not part of the approved Display plan): needs its own plan + approval before any code (CLAUDE.md: plan first, ask first).
- Questions to settle in that plan: which things count (launchd agents `com.boris.*`/openclaw gateway, butler-ambient service + panel, cron jobs of `openclaw cron`, sub-agents/sessions, MarkView projects, Ollama if/when on, spawned shell processes); read-only vs start/stop buttons (default: READ-ONLY; stop/restart only with explicit approval per action); log sources and redaction (logs may hold personal text: panel shows tails only, never ships them off the Mac); refresh cost on the 3 s panel poll.
- Starting point found so far: Diagnostics page + `components.py` snapshot already list models/executables; service log `~/.local/share/butler-ambient/logs/service.log`; panel.log lazily created.

### FINDING during Step 1 (needs the owner's decision; NOT implemented)
Live test showed the panel follower is correct but covers less than the plan assumed (L-2026-10-26-16): `butler-dispatch` completions wake the TELEGRAM session (hard-coded in `~/.openclaw/workspace-butler/lib/dispatch.py:74`), and the panel agent sometimes says «запущено» without a tool call.
- Option P1 (small, in scope of the approved `panel_preamble` sentence): add a rule to the panel preamble — never promise a later answer; do the work in this turn, or start it with `./bin/butler-dispatch` and say honestly that the result will come in Telegram. Ask: approve P1?
- Option P2 (changes the butler core): make `lib/dispatch.py` wake the session that started the job (needs a session key passed through) so the result lands in the panel. Not proposed without a separate decision.

## PLAN — Butler Back Burner Researcher (2026-10-27; approved; spec: docs/features/butler-back-burner-researcher; plan: ~/.claude/plans/i-need-you-to-abstract-mountain.md)
Trigger: the owner wants long-running topic folders (micro data-center research, a business-plan folder) improved a little every night by Claude Opus 5.5: read the folder, find the best gap, search the web, improve the documents in place, so each folder converges to an accurate, sourced, actionable body of work.
Owner decisions (AskUserQuestion, 2026-10-27): folders in the vault `Back Burner/<Name>/` (DEC-001); edit in place + snapshot + guard + one-command undo (DEC-002); every active folder gets a run every night, sequentially, capped (DEC-003); one short Russian Telegram note per run (DEC-004); the owner moves his existing data-center notes in himself, so there is no seeded brief. DEC-005 (confined worker, no bypassPermissions) is proposed, covered by the approved plan.
Audit facts (verified 2026-10-27): the vault is write-once for content (no `edit` rule outside Daily Notes/Tasks/Goals/Travel); dispatch cannot use the vault as cwd (`ALLOWED_PROJECT_ROOTS`); `lib/dispatch.py` starts claude with `--permission-mode bypassPermissions` and no tool limit; every dispatch worker posts start/milestone/done lines and wakes the butler; claude 2.1.311 has `--restricted --tools --strict-mcp-config`; AGENTS.md is 11 653 of 12 000 chars, so the playbook goes in `docs/back-burner.md` plus one row; `ai-settings.json` already routes curate/news/code to `claude-opus-5-5`, but cron prompts pass `--model` explicitly; the scheduler template is `Core.schedule_mail_readings` (service.py:138).
Backups first: every edited live workspace file (`lib/dispatch.py`, `policies/write.yaml`, `lib/memory.py`, `AGENTS.md`, `CLAUDE.md`) is copied to `backups/backburner-pre-2026-10-27/` before the edit.
- [x] 0. Design, MarkView feature `butler-back-burner-researcher` (SRC-001, DEC-001..005, REQ-001..007 draft, no criteria ticked), this plan section.
- [x] 1. Workspace `lib/dispatch.py`: route `backburner` (claude-opus-5-5, 2700 s) with `tools` (confined: `--restricted --tools … --allowedTools … --strict-mcp-config --permission-mode acceptEdits --permission-prompts none`) and `silent` (no status line, no butler wake) — DONE 2026-10-27. Installed atomically in the live file (pristine backup `backups/backburner-pre-2026-10-27/dispatch.py`, sha256 69cd47ae…; the patch script is assertion-guarded and the tested scratch file is byte-equal to the installed one). As built: `_build_command` is UNTOUCHED (the ambient `test_work_tasks` harness replaces it with the four-argument form; my first version passed `task_kind` to it and broke 7 tests, found only after installing, L-2026-10-27-22); new `_check_confined`, `_confined_command` and the `_command` router are used at the three call sites; `silent` only changes `_monitor`; a confined route on a non-claude backend is refused early in `start_dispatch` and `core_start`; `ai-settings.json` can change the model of the route, never `tools`/`silent`. Evidence: `implementation/butler-core/tests/test_backburner_dispatch.py` (13 tests, red for the right reasons before the change; `BUTLER_DISPATCH_UNDER_TEST` runs it against a candidate or mutant file); mutation 21/21 caught with a clean control, two mutants required the contract test itself; butler-core full suite 243 OK (exit 0); ambient suite with its own venv 836 tests, exactly the 3 known failures (dialogue/attention `reaction`); with the pyenv `python3` the ambient suite shows 151 environment errors (missing butler_core/cv2/webrtcvad), so it is not the right interpreter for it. Real smoke test (claude 2.1.311, claude-sonnet-5-5, OAuth, scratch dir, exact flags): edit inside the folder worked, Write outside refused (permission denial, no file created), Bash disabled, WebSearch and WebFetch worked, cost $0.037. NOT verified: a real claude-opus-5-5 run through `lib.dispatch` (the smoke test ran the same flags directly, on Sonnet). The cycle harness must start claude with stdin on /dev/null (it waits 3 s for stdin otherwise). Finding: `implementation/news-video/live-patches/lib/dispatch.py` is a stale snapshot (341 differing lines: old node path, no owner AI settings), not a mirror; left untouched, so the plan's "keep in sync" does not apply.
- [x] 2. Workspace `lib/backburner.py` + `bin/butler-backburner` — DONE 2026-10-27 (installed live, inert until step 4 schedules it). Sources versioned in `implementation/butler-core/workspace/{lib/backburner.py,bin/butler-backburner}`; live copies are byte-identical (cmp). Also installed: `policies/write.yaml` rules for `Back Burner/**` (create/edit with `from: [backburner]` + source metadata → allow; move with `managed_by: ai-butler` → allow; backup in `backups/backburner-pre-2026-10-27/`), `Back Burner` added to `DEFAULT_VAULT_ROOTS` in `lib/memory.py` (repo mirror updated, cmp identical). DEVIATIONS FROM THE APPROVED PLAN (all in the safer direction; please confirm): (1) undo MOVES files a run created to `_researcher/undone/<run>/` instead of deleting them — `vault.delete` only accepts research-queue stubs and never passes `from`, so the planned delete rule could not work without widening that guard; `vault.move` already exists, so undo never deletes anything and `vault.py` is untouched; (2) the policy `from` value is a LIST — `_match_rule` tests `meta.get('from') not in frm`, so a plain string would match any value containing it (`backburner-undo`); a test pins this; (3) related-note context for the worker is limited to `Research/AI Generated Research/`, `Knowledge/`, `Goals/` (no Daily Notes, People, Projects, mail) because the context goes to a cloud model — widen `CONTEXT_ROOTS` only on the owner's word; (4) extra guards beyond the plan: max 5 new documents per run, journal/sources may not shrink >35%, a run is recorded as `applying` before each write and `recover_interrupted` puts back a half-applied run at the next cycle start, notes are keyed by run id (not date) so a second same-day manual run is not deduplicated away. Evidence: `implementation/butler-core/tests/test_backburner_workspace.py` 88 tests OK (71 at the first install) (fixtures cut vault root, audit, snapshots, core and state; module-level canary proves the REAL audit log and `Back Burner` folder were not touched; a core-on variant proves each write becomes a `vault.write` operation and lands); mutation `scratchpad/mutate_backburner.py` 85/85 caught with a green control (50 at the first install) (found and fixed on the way: a no-op run still messaged the owner because the journal counted as a document change; `stage()` reused a leftover staging copy). Real-workspace smoke: `./bin/butler-backburner list` exit 0 (nothing to list: the real `Back Burner/` is empty, the owner has not moved notes in yet). NOT verified: the real worker end to end, `brctl download` on a real iCloud placeholder, a live `run` against the real vault, notify through the real core (`research` delivery kind is added in step 4). ADDED later the same day: brief `ignore:` and `readonly:` lists (the owner chose an ignore list for the MarkView project Sirius Art; entries are cleaned, match a path or any parent folder or a glob, can never hide the brief, journal or summary; readonly paths are readable but every change to them is refused); `overview()` and `list --json` (next night, last result, model) for the panel; progress, back-off and the Telegram note now follow really changed documents, not the worker's own `improved` list; `last_run_refused` (sanitized, max 5 x 120 chars) is passed to the next prompt so refused edits are not repeated; `bin/butler-backburner` pinned to `/opt/miniconda3/bin/python` like `butler-dispatch` and butler-core's `WORKSPACE_PYTHON` (tested under `env -i PATH=/usr/bin:/bin`). Full butler-core suite 331 tests, exit 0.
- [ ] 3. Worker prompt `state/backburner-worker-prompt.txt`, `_brief.md` template, playbook `docs/back-burner.md`, one row in AGENTS.md and CLAUDE.md — WRITTEN 2026-10-27, not closed. Prompt reviewed read-only by a fresh prompt-reviewer with the validator code open (12 findings; each checked against the code, applied except one: banning the budget from search queries would hurt results); it now uses a countable web-call budget instead of minutes, says that the brief's own conventions win over the prompt defaults, explains `ignore:`/`readonly:`, shows `run-summary.json` as a literal example and separates instructions from data. Installed live and mirrored in `implementation/butler-core/workspace/{state/backburner-worker-prompt.txt,docs/back-burner.md}`; the playbook's first lines say the nightly job is NOT scheduled yet. AGENTS.md and CLAUDE.md: one row, 11,458 to 11,594 of 12,000 chars, identical. Brief template = `BRIEF_TEMPLATE` in `lib/backburner.py`. Both owner folders got DRAFT briefs, `status: paused` (written through `lib.vault`, audit ids 7ca4577e…, 6b922989…); `Sirius Art` has `ignore: [tasks]` and `readonly: [docs/features, notes]`. They wait for the owner's review. NOT done: one real agent turn proving the AGENTS row is read within the bootstrap cap, and a real worker run (dry run on MyDataCenter).
- [x] 3b. Owner visibility (owner request 2026-10-27: he hopes to see it in the Butler app, in the schedule or elsewhere): one row per folder in the panel's «Расписание» list (status, next night, last run, model; pause/resume/stop call the CLI; «Запустить» starts that one folder as a tracked core operation, see below). DONE in the repo only: `ambient-awareness/butler_ambient/schedules.py` (no Swift change; the job buttons are generic), `tests/test_management.py` 23 tests (8 new), mutation 28/28 caught with a green control; real smoke against the live CLI under a minimal environment shows both folders as «пауза». Full ambient suite 844 tests, only the 3 known failures (re-confirmed on a clean HEAD worktree). UPDATE 2026-10-27 (after step 4): «Запустить» now submits one `backburner.cycle` (principal `voice:owner`, fresh key per press, `only` = the folder) through `butler_core_client` and reports whether the core took it; missing core, outage, refusal and a denied operation each give a one-line reason plus the terminal command (`schedules.py` `_backburner_run`; 5 new tests, `test_management.py` 26 OK; mutation `mutate_schedules.py` 43/43 caught, green control). The 0.9.3 refusal of a non-claude model for a confined route is in the same wheel (`test_catalog.py` 17 OK, 3 guard mutants caught). Full ambient suite 849 tests: the same 3 failures as before (`test_dialogue…reaction_occurs_once…`, `test_attention…delayed_reaction…`, `…status_question…`), each re-run on a clean HEAD worktree and failing there too. Owner decision 2026-10-27: the button refuses a folder that is paused, done or without a status («сначала нажмите «Продолжить»»), because a manual run ignores the pause; the terminal `run` is unchanged (new test, 5 more mutants; `test_management.py` 27 OK, `mutate_schedules.py` 48/48, green control; full ambient suite 850 tests, the same 3 known failures). INSTALLED 2026-10-27 after the owner's explicit go-ahead (25 display cards were on screen and were wiped by the restart): wheel `butler_ambient-0.9.3` sha256 90371966…, backup `backups/ambient-pre-panel-work-2026-10-26/installed-after-0.9.2/`, installed package diff-identical to the source, `launchctl kickstart -k` of `com.boris.butler-awareness`. Live check: `ui-state` version 0.9.3, display cards 0; `ui-schedules` lists «Back Burner · MyDataCenter» and «Back Burner · Sirius Art» (both paused, 00:30–06:00 America/Chicago, claude-opus-5-5), and the six moved crons now show «модель агента Butler» instead of `claude-opus-4-8`. SECOND INSTALL 2026-10-27 16:10 (wheel sha256 2bbe4056…, backup `installed-0.9.3-first`, display was already empty so the restart cost nothing) after the owner could not find the feature: the section is «Расписание» (not «Задания»), the window opens on «Дисплей», and the refusal text named a nonexistent button «Включить»; the real button is «Продолжить». Fixed in code, test, changelog, playbook (repo and live), task log and memory; lesson L-2026-10-27-27. Verified in the real window by screenshot (rows «Back Burner · MyDataCenter» and «· Sirius Art» in «Расписание», 18th and 19th of 22) and through the live service: `ui-schedule-control` run on the paused folder answers «Папка на паузе: сначала нажмите «Продолжить»…», no operation created, `list` unchanged. THIRD INSTALL 2026-10-27 ~16:30 (wheel sha256 41573692…, backup `installed-0.9.3-second`, display empty) after the owner's first real press of «Запустить» on «Sirius Art» (both folders were set active with «Продолжить») answered «Ядро Butler не приняло запуск» and created nothing: the panel sent target `backburner:Sirius Art`, butler-core accepts targets only as ids (`contracts.ID`), so a space or any Cyrillic letter is refused (harness slugs keep Cyrillic, so the slug would not have worked either). Fix: target = `backburner:` + 12 hex of sha256(name), the folder stays in `params.only`; the refusal now shows the core's own reason (cut to 120 chars). Tests: panel `test_management.py` 29 OK (full-match check of target and key for «Sirius Art», «Дата-центр», «Дом <b>;rm», 80 chars; core reason shown), core `test_backburner.py` 34 OK incl. `test_a_panel_press_is_accepted_for_any_folder_name_because_the_target_is_an_id` (REAL `Core.submit` with principal `voice:owner`: hashed target accepted, the old shapes raise OperationError), mutation `mutate_schedules.py` 53/53 with a green control, full ambient suite 852 tests with the same 3 known failures. Lesson L-2026-10-27-28 (a mocked client hid the callee's contract). butler-core itself unchanged (still 0.17.0). NOT verified live: a successful press of «Запустить» on an ACTIVE folder (it runs Opus for up to 45 min on an unreviewed brief; the owner's own next press is the proof, I will not press it).
- [x] 4. DONE 2026-10-27 (deployed, switch OFF): core: `adapters/backburner.py` (`DispatchAdapter` pattern, tracked), `Core.schedule_backburner` + `_operation_changed` branch (alarm `backburner:cycle`), `config.py` section, `deploy.py` `wave_backburner` (switch OFF, delivery kind `research` 5/day), `tests/test_backburner.py`, CHANGELOG and version (no `test_boundaries.py` entry was needed: that suite is green). Deploy through `deploy.py`, gated on the test exit code, not a pipe.
  Result: butler-core 0.17.0 deployed 15:37 CT after a backup (`backups/butler-core-pre-0.17.0-2026-10-27/`: the 0.16.0 package, state records, active config v11, the workspace client). Gate: full suite 374 tests, exit 0 (not through a pipe). Config v11 → v12: 14 paths added (all `backburner.*`, `operations.backburner.cycle.*`, `limits.workers.backburner`, `delivery.initiative.research.*`, `scenarios.backburner.enabled`), 0 removed, `personas.butler.actions` changed by the one new action. `doctor`: core 0.17.0, config 12, adapter `backburner` present, scenario `backburner` false (`butler-core switched backburner` exits 1), no operation submitted. The one alarm, `system3:model` (lesson analysis: ConnectionRefusedError), dates from 2026-10-26 13:27, before this work: Ollama is off by the owner's choice. Mutation: harness `mutate_backburner.py` 112/112 caught; core `mutate_core_backburner.py` 56 mutants, 3 survivors (end boundary of the window, 20-name cap on failing folders, adapter registration), each closed with a test and re-run caught; control green both times. Found on the way, while wiring the panel button: a one-folder run would have saved the harness defaults over the owner's schedule that the panel reads (fixed in `cycle()`, pinned by a test and two mutants; lesson L-2026-10-27-26). `docs/back-burner.md` STATUS updated (job installed, switch off).
  How to turn it on (only on the owner's word): set `enabled: True` for the `backburner` scenario in `deploy.py` `wave_backburner` and run `deploy.py` again; a runtime flip is lost at the next deploy.
- [ ] 5. Live evidence: dry run on the owner's moved folder; one live run with diff reviewed in Obsidian, audit entries, one Telegram note with a messageId, then `undo` byte-identical to the snapshot manifest.
- [ ] 6. Switch `backburner` on (only on the owner's word); next morning: one succeeded `backburner.cycle`, note after 08:00, a second tick the same day submits nothing.
- [ ] 7. After ~5 runs the owner judges quality (score trend in `_researcher/status.md`); then tick the evidenced MarkView criteria and, on his word, archive the feature (see project memory on closing features).
Also open: (a) the repo's `implementation/news-video/live-patches/lib/dispatch.py` was already stale before this work (codex binary candidates, Node runtime) and is NOT synced with the live file; the live file is the source of truth, pristine backup in `backups/backburner-pre-2026-10-27/`; (b) DONE 2026-10-27, owner said "перевези все на sol-6.1 и дай возможность конфигурить": the six crons (news-digest morning/evening, deep-research-daily, research-curate-daily, inbox-classify noon/evening) no longer pin `--backend/--model`; `config/ai-settings.json` routes news, research, curate, classify to codex `gpt-6.1-sol` (editable in the panel's «Задачи · <kind>» rows); `docs/research-pipeline.md` and both worker prompts lost their Opus 4.8 wording; backups in `backups/model-move-2026-10-27/`. `backburner` stays on claude Opus 5.5: its confinement flags exist only for claude (the panel refuses another choice). Two July one-shot retry jobs still mention opus-4-8 and were left alone. Not yet proven by a real run: the first is `news-digest-evening` at 18:00 CT; check `state/dispatches/<id>/meta.json` for the model that ran. `ai-settings` pairs must be in `config/model-catalog.json` with `fetched_at` at most 7 days old, otherwise dispatch raises "Invalid owner Butler AI Settings"; (c) WebFetch cannot be confined by URL, so rule 5 of the worker prompt and the playbook's no-secrets rule are the only barrier.
Open for the owner: the first folder (he moves his notes into `Back Burner/<Name>/` and adds a `_brief.md`, or runs `new`); the defaults (start 00:30 CT, cutoff 06:00, 5 runs, 45 min, ≤3 documents per run, 35 % shrink guard) can be changed at any time.

## PLAN — Back Burner result on the display (owner request 2026-10-27, after the first run of «Sirius Art»; approved with «Дисплей и Telegram»)
Trigger: the first run (20261027-161738-10d845, applied, 222 s) delivered its note only to Telegram (`dl-8e6b4a2c`, kind `research`, delivered). Owner: the result must show mainly on the display («Дисплей»), not in Telegram. This changes DEC-004 of `butler-back-burner-researcher` (a Telegram note per run); to be recorded as a new decision once he answers.
Facts: the display is fed by `Display.present(card, origin="agent")` through the `display` command on `~/.local/share/butler-ambient/ambient.sock` (the MCP bridge `butler_display` uses the same socket, JSON line `{"command":"display","args":{card}}`); it has no privacy gate (DEC-048), cards are in memory only (a restart or a real close wipes them, DEC-047), `replaces` redraws an earlier card in place, buttons are reply / link / reveal (never approve or run). The harness `lib/backburner.py` already renders the note text and calls `_notify`.
Design: (1) after a run that changed something, asked a question or hit a conflict, the harness builds a text card «🔥 <Name> · день N» (improved, key fact, score before → after, questions, files changed) and presents it through the socket; (2) `replaces` = the id of the folder's previous card, kept in `state/backburner/<slug>.json`, so each folder has one live card instead of a pile; (3) buttons: reveal the folder, link to the folder's `_researcher/status.md` in Obsidian (if the `obsidian` scheme is allowed), reply «Покажи журнал <Name>»; (4) a card that could not be shown (service down) is recorded in the run record (`display_error`) and never fails the run; the Telegram note is sent either way; (5) tests with a fake socket, the real card validator (`Display.validate`) against the card the harness builds (lesson L-2026-10-27-28), mutation run; (6) install: workspace `lib/backburner.py` only, no ambient restart, no core redeploy.
Owner's answer 2026-10-27: «Дисплей и Telegram» — the card on the display AND the Telegram note as before. So there is no fallback logic: the card is shown in addition to the note, and a display failure is only recorded.

### Review — Back Burner result on the display (2026-10-27, done except REQ-008 criterion 6)
- [x] MarkView: DEC-006 (accepted, owner's «Дисплей и Telegram»), REQ-008 (criteria 1-5 ticked), discussion note with the evidence.
- [x] Tests first: `DisplayCardTest` (18 tests) in `tests/test_backburner_workspace.py`; the card is checked against the real `Display.validate` for awkward names (200 x, 70 Ж, markup in the name) and worst-case worker output; a CommonMark parser (markdown_it) checks that worker text never becomes markup; the socket client is tested against a fake server (ok, refused, error, garbage, silent).
- [x] Harness `lib/backburner.py`: `render_card`, `_md`, `_score`, `_present` (ambient socket, `display` command), `_show` (redraw through `replaces`, new card when the display forgot it, never raises), `display_error` in the run record, `present=` threaded through `run_folder`/`cycle`.
- [x] Mutation: 148/148 caught (a survivor exposed the missing 200-character folder name case; fixed). Suites: workspace 116 OK, whole butler-core 393 OK (exit 0).
- [x] Installed: `lib/backburner.py`, `docs/back-burner.md` in `~/.openclaw/workspace-butler` (backup `backups/backburner-pre-display-2026-10-27`); CHANGELOG 0.17.0 note; no core release, no ambient restart, AGENTS.md/CLAUDE.md untouched.
- [x] Live proof: the two finished runs (Sirius Art, MyDataCenter) rendered from their real run records and presented through the real socket; `ui-state` = 2 text cards with 3 buttons each; screenshot of the «Дисплей» section shows the card.
- [ ] Not proven: the card from a run that ends on its own, the `replaces` redraw on a second run, pressing the three buttons, the agent's answer to «Покажи журнал «<Name>»». These close with the next real run and one press.

## PLAN — Butler PDF Export (owner request 2026-10-27; MarkView feature `butler-pdf-export`) — CANCELLED BY THE OWNER 2026-10-27, nothing implemented
Outcome: asked for engine, surface and output folder, the owner picked the engine (Chrome + python-markdown) and answered «Отмени PDF» to the other two. The feature is archived in MarkView (his word). Only the scratchpad spike and this plan remain; the spike showed that headless Chrome 156 can do the cover, Cyrillic fonts, table headers and page numbers with no new dependency, in case the idea returns.
Goal: pick any file or folder, get one beautiful PDF: designed cover with a background, table of contents with page numbers and links, good Cyrillic fonts, running header/footer, proper tables, highlighted code, callouts, images. All local (the notes are private; no cloud converter such as Adobe's `markdown_to_pdf`).
Spike (scratchpad `pdfspike/`, 2026-10-27, not product code): headless Chrome 156 printed a 4-page A4 PDF with a full-bleed gradient cover, footer page numbers via `@page` margin boxes, Cyrillic in Charter/Athelas/Avenir Next (embedded), a table header repeating on the next page, a code font. `string-set` running headers do not work in Chrome, so the header text comes from Python.
Engine options: (A) headless Chrome + python-markdown + pygments + PyMuPDF — everything already installed, zero new dependencies; TOC page numbers by a two-pass render (first pass finds each heading's page with an invisible marker, second pass prints the numbers); PyMuPDF adds PDF bookmarks and metadata. (B) pandoc + XeLaTeX — installed, top typography, but templating Cyrillic, covers and callouts is heavy. (C) WeasyPrint — best CSS paged media (`target-counter`), but its Python import fails here (pango missing), so it needs `brew install pango`, a new system dependency.
Proposed design: `workspace/lib/pdfexport.py` + `bin/butler-pdf <path> [--theme editorial|modern|compact] [--title ...] [--out ...]`. Input: a file (`.md`, `.txt`, code files) or a folder (all `.md` in natural order, one chapter per file, subfolders as parts, `ignore:` and `_researcher/` machinery skipped unless asked). Themes with installed fonts only: editorial (Charter/Athelas, cream paper, deep-blue cover), modern (Avenir Next), compact. Cover background generated from the title (gradient and pattern), optional `--cover-image`. Markdown features: tables (zebra, repeating header, no row split), fenced code (pygments), Obsidian callouts `> [!note]`, wikilinks as text, footnotes, local images (only under the source folder), YAML frontmatter → title/author/date. Safety: raw HTML escaped, no scripts, no remote resources, Chrome started with a throwaway profile and no network use; output outside the vault by default. Display: the finished PDF appears as a card on the display with «Открыть» (link) and «Показать в Finder» (reveal) buttons. Tests: renderer unit tests, a real Chrome render in a temp dir checked with PyMuPDF (page count, TOC entries with the right page numbers, bookmarks, fonts embedded, Cyrillic text extractable), visual check of the pages by screenshot, mutation run. Playbook `docs/pdf-export.md` + one row in AGENTS.md/CLAUDE.md (11,594 of 12,000 chars: measure first; may need to trim).
Open questions for the owner: engine (A/B/C), surfaces (CLI and Butler agent only, or also a picker in the panel, which needs a Swift rebuild), output folder; see the question set of 2026-10-27.

## DONE — Semantic reindex failed (cron semantic-reindex-nightly, 2026-10-27 03:30; owner report 2026-10-27 evening)
- Cause 1 (the night's failure): `bin/butler-reindex` called bare `python3`; in the agent shell that is Python.framework 3.12 without numpy. Pinned to `/opt/miniconda3/bin/python`, as nine sibling scripts already are (live-only script, not in the repo; backup `backups/reindex-interpreter-2026-10-27`). Index caught up by hand: 2901 files, built 2026-10-27 19:18.
- Cause 2 (reproduced twice after the pin): `lib/knowledge_sources.wait_for_quiet` asks the ambient socket with a 0.5 s timeout before every embedding batch and raised on the first miss; the service runs at 150 %+ CPU with `analysis_busy` and answers up to 0.39 s even idle. Now it raises only after 5 misses in a row (a busy answer resets the count). Tests `QuietWaitTest` (5) with a fake ambient socket; 5 mutants all caught (one survivor exposed the missing reset test); core suite 401 OK. Installed live (repo == live). Not caught red-handed: the underlying socket error was never printed by an instrumented run, so the 0.5 s-timeout reading is the best-supported explanation, not a proven one.
- Verification: manual `openclaw cron run` of the nightly job after the install; see the run record in the review line below.


## PLAN — Failed cron jobs in the panel schedule (owner request 2026-10-27, screenshot "Fix failed services"); AWAITING APPROVAL, nothing changed yet
Diagnosis (run records `~/.openclaw/cron/runs/*.jsonl`, session transcripts, `jobs-state.json`):
- `lessons-daily-auto-confirm` (2 errors in a row, flaky since 2026-05): the tools succeed every time (auto-confirm + bootstrap). The run is marked failed because the model sometimes ends its turn with NO text ("Agent couldn't generate a response", 4 output tokens). Runs that end with the literal `NO_REPLY` are `ok`. The prompt says "Silent" but never names the token. Also `delivery: {}` resolves to channel `last`, which cannot resolve with telegram+whatsapp ("Channel is required...").
- `lessons-weekly-decay` (23 errors in a row, never green since 2026-05): (a) delivery is `announce -> telegram` without a `to` target, so a finished run is reported as failed ("Delivering to Telegram requires target"); (b) the only job that pins a model (`anthropic/claude-sonnet-5` -> claude-cli runner); the 2026-10-26 run stalled before execution start (60 s); every other maintenance job uses the default agent model; (c) historic `butler-lesson --help (agent) failed` is already fixed by the 2026-10-24 edit of `bin/butler-lesson` (--help exits 0 now).
- `retry-*-after-claude-reset-2026-07-24` (3 jobs, disabled, "paused"): one-shot July retries that died in preflight (`model: "default"` rejected by the allowlist). The Claude limit they waited for reset 3 months ago; they only add noise to the schedule.
- Not in scope, flagged: `bamberg-news-evening` 1 error ("Claude CLI turn output exceeded limit", known bamberg output cap; one miss, watch the next run). `butler-lesson auto-confirm` adds +0.5 per matching session FILE, so every lesson gains +9 daily / +20 weekly and the priorities have saturated (all 10 stars): a design bug in `lib/lessons.py`, separate decision.
Proposed changes (all through `openclaw cron edit|rm`, never by hand-editing jobs.json; backup of `jobs.json` first):
- [ ] daily: set `delivery` to mode none; append to the message "End with exactly NO_REPLY unless something noteworthy" (same convention the OK runs already use).
- [ ] weekly: remove the model pin (use the default agent model), delivery -> mode none (it is a silent job by its own text; healthy silent jobs use none), same NO_REPLY sentence.
- [ ] delete the 3 stale `retry-*` jobs (look at each once more before removal).
- [ ] verify: `openclaw cron run` for both lessons jobs, read the run record + transcript (status ok, no empty final turn); next scheduled night run of the daily job is the real proof.
- [ ] lessons.md: rule "silent cron prompts must name NO_REPLY; silent maintenance jobs use delivery none".

### Review — Failed cron jobs (2026-10-27, approved by the owner, done)
- [x] Backup `~/.openclaw/cron/jobs.json.pre-lessons-fix-2026-10-27`.
- [x] `lessons-daily-auto-confirm` (id 18f50715…): `openclaw cron edit` -> `delivery.mode none` + NO_REPLY sentence in the message (diff checked: only those two fields changed).
- [x] `lessons-weekly-decay`: recreated with `openclaw cron add` (new id d91d9231…, no model pin, delivery none, same schedule `0 3 * * 1` America/Chicago, `--exact`); old job removed. `cron edit` cannot clear a model pin.
- [x] Removed the 3 stale `retry-*-after-claude-reset-2026-07-24` jobs.
- [x] Proof: manual `openclaw cron run` of both -> status ok, model gpt-6.1-sol (default), transcript ends with `NO_REPLY`, delivery not-requested, consecutiveErrors 0. The weekly run also sent one Telegram note through `butler-notify` (the noteworthy path): "0 session files scanned in 7 days, rule usage not verified".
- [ ] Not proven yet: the real scheduled runs (daily 23:30 tonight, weekly Mon 2026-11-02 03:00). The "empty final turn" failure was intermittent (~50%), so one green manual run is evidence, not proof; the next 3-4 nights are the proof.
- Open, separate decisions (not changed): (1) CORRECTED 2026-10-27: `auto_confirm_from_sessions` is an intentional stub since 2026-10-25 23:31 (`lib/lessons.py` returns early, REQ-061: a keyword match is not evidence of application); "scanned 0 session files" is its fixed output, not a scan failure. What really remains: priorities in `state/lessons-priority.json` are inflated by the old +0.5-per-file bumps (49.5 .. 1694; 8 May lessons at ~1692), so the top-5 injected by bootstrap is frozen on the oldest lessons; and the cron prompts still call the stub (the weekly run sent a false-alarm Telegram note because of it); (2) `bamberg-news-evening` 1 error "Claude CLI turn output exceeded limit", watch the next run.

### Review — auto-confirm stub follow-up (2026-10-27, owner approved both options)
- [x] Cron prompts (backup `jobs.json.pre-stub-removal-2026-10-27`): the auto-confirm call and my "notify if noteworthy" line are removed from both lessons jobs; daily = bootstrap only, weekly = decay + bootstrap; both end with `NO_REPLY`, delivery none.
- [x] Priorities: `state/lessons-priority.json` backed up (`.pre-reset-2026-10-27`), all 23 set to 1 (was 49.5..1694); bootstrap rebuilt; top-5 now the five newest lessons.
- [x] Proof: manual runs of both jobs -> ok, no notify, transcript ends `NO_REPLY`.
- [ ] Note: with last_used = 2026-10-25 on every lesson, the weekly decay lowers all priorities to 0 about 2026-11-24 (floor 0); ranking then falls back to id recency, the same order as now. Manual `butler-lesson confirm` is the only way to raise a lesson.
- Panel «Компоненты и CLI»: «Диалог и намерение» is red because the dedicated dialogue Ollama (`com.boris.butler-dialogue-ollama`, 127.0.0.1:11435, DEC-073) is not loaded in launchd; «Зрение» probes 127.0.0.1:11434, which is up (ollama serve started 19:05 today). Not started: the owner stopped Ollama on purpose on 2026-10-26; waiting for his word.

### Review — "fix everything" round (2026-10-27 evening, owner: «Чини все, можешь запустить ollama, но если комп начнет тормозить — откажись от ollama locally»)
- [x] Dialogue Ollama: `launchctl bootstrap gui/501 ~/Library/LaunchAgents/com.boris.butler-dialogue-ollama.plist` -> 127.0.0.1:11435 up; the panel's own `LocalAnalyzer(...,dialogue=True).check_local()` for `qwen3.5:9b` = READY (so «Диалог и намерение» turns green). A real request answered in 6.2 s; guard script sampled 10x over 60 s: load1 8.1-9.3 (baseline 10.5), memory free 72-80 %, swap 0 -> no slowdown. Guard rule agreed with the owner: if the machine slows, `launchctl bootout gui/501/com.boris.butler-dialogue-ollama` and stop using local Ollama (11434 `ollama serve` was already up since 19:05, not started by me).
- [x] Bamberg `FailoverError: Claude CLI turn output exceeded limit` (3 of the last 16 runs, 25-55 min each, lost): set `agents.defaults.cliBackends.claude-cli.reliability.outputLimits` maxTurnRawChars 8 MiB -> 32 MiB, maxTurnLines 20000 -> 60000 (backup `openclaw.json.pre-bamberg-output-limit-2026-10-27`). The error does not say which limit tripped and per-turn sizes are not logged, so the new numbers are headroom, not a measurement. Applied by `openclaw gateway restart` (no job was running; next was 21:30).
- [x] Telegram `butler` ingress was `disconnected` ("Bad Gateway | Telegram ingress worker exited with code 1", auto-restart 2/10); after the gateway restart butler, tetyana-dyck and WhatsApp are all connected.
- [x] State after: 17 jobs, scheduler intact, both lessons jobs ok (0 errors); only `bamberg-news-evening` still shows its old single error.
- [ ] Not proven: the Bamberg fix (next real runs tonight 22:00 / tomorrow ~10:00 CT; with ~19 % failure rate per run it needs several runs); whether the ambient service now processes the 45k pending originals without slowing the machine over hours (watch it; the stop rule above applies).

# Owner-local single-user mode — review 2026-10-28

- [x] Record the owner's report and explicit decision in MarkView: BUG-010 and Recordings DEC-097. The bug report is under `docs/bugs/`, which the repository currently ignores.
- [ ] Broader local identity-gated paths still need review; no identity is forged. History access is separate from raw access with consent, pause, archive-off and cached-media protections. On metadata-only sampling the initial release falsely hid history in 2 of 19 successful polls when the detector reported multiple faces; the owner says he is alone. The revised single-user display policy no longer inherits automatic identity/crowd classifications: after installation 25/25 polls kept history visible, including one multiple-face report, while raw access stayed denied in all 25. Voice summaries and capture retain stricter participant, sensing and call gates.
- [x] Full ambient suite 892/892. Installed only six changed ambient modules and tested panel executable, backed up in `~/.local/share/butler-ambient/release-backups/single-user-20261029T015130Z` and `single-user-voice-20261029T015641Z`, restarted only the Butler service, and enabled single-user history. Live metadata reports Recordings and Observations visible (11,225 and 3,022 rows respectively); no transcript or audio content inspected. Voice navigation was checked with synthetic data; real owner speech remains untested.
- [x] Follow-up privacy/UI audit: corrected the initial release's accidental gallery-path visibility and cached gallery image when only history was permitted; installed under backups `single-user-gallery-20261029T020016Z` and `single-user-cache-20261029T020246Z`. Installed and source gallery regressions pass, panel 279/279, final full Python suite 893/893. The panel now reports hidden history and denied originals accurately.
- [ ] Extend identity-independent local use: an explicitly addressed, read-only spoken observation summary is installed, independent of the general-conversation preference. It never dispatches to the agent, never asserts identity, rechecks mode/consent/pause/recording, fresh participant sensing, company and call safety during speech, invalidates queued work across hard closes and mode changes, and rejects stale requests. Its source tests pass, including no retention cleanup and immediate cancellation without stopping unrelated disclosure audio; final full Python suite 909/909. Panel 280/280 includes immediate clearing of history when mode is disabled. Voice output was explicitly off in the owner's settings and was left off, so no real spoken output was tested. Other local identity-gated paths still need review; protected commands and raw media retain their existing gates.
- [x] Local feedback/voice episode viewing: owner-local rows survive a soft identity failure while export and privileged context are cancelled; local reads use the separate history signal. Explicit pause/revocation clears rows; corrections retain the stricter gate. Native tests cover cache clearing on mode off or first failed poll, raw image removal and disabled corrections. Full Python 911/911, panel 282/282, installed-source focused 3/3; installed hashes match. Backup `single-user-feedback-20261029T025141Z`.

# Dictation start/stop — review 2026-10-28

- [x] Recorded owner's report as MarkView BUG-011; isolated old capture and in-flight recognition by session, and clipped audio at service start/stop boundaries.
- [x] Kept dictation active through silence and until Stop; explicit interruption and existing text limits remain. Focused source and installed tests 30/30. Installed two modules with backup `dictation-boundary-20261029T025926Z`; restarted only Butler's service.
- [ ] Live speech verification by the owner: real audio and transcript contents were not inspected. The boundary is based on command receipt and one-second microphone-block timestamps, not a hardware timestamp of the UI click.
- [x] Final full ambient Python suite: 914/914. A bare Swift binary cannot resolve two app-bundle resources; the temporary bundled executable with installed resources passed 282/282 layout checks.

# Single-user feedback restart — review 2026-10-28

- [x] Restore persisted feedback for local viewing after restart despite transient identity failure, using a separate read-only cache and without restoring agent contexts, fragments or correction targets. Explicit pause, archive-off and consent revoke block it; expired text is cleared.
- [x] Source and installed regressions 44/44; feedback learning 20/20. Installed two modules, backup `local-feedback-restore-20261029T030702Z`, restarted only Butler; metadata confirms restoration and history visible while raw access remains denied. No owner content inspected.
- [x] Full final Python suite 917/917; all 13 changed runtime Python modules match source, installed panel matches the previously tested binary.
- [x] Local rule list uses a nonmutating, tombstone-filtered reader in single-user mode, with the source grant and local scope rechecked before return. Pause, archive off and consent revocation block local browsing; the panel marks it read-only and disables mutation controls. Existing rule mutations and agent dispatch remain strictly gated. Installed with backup `local-rules-20261029T031258Z`; source and installed feedback tests 22/22, bundled panel 284/284.

- [x] Final source suite 919/919; all 13 modified ambient modules and the 284/284 tested panel match installed artifacts.

# Snapshot permission recheck — review 2026-10-28

- [x] Recheck access at the end of panel snapshot assembly; strip raw image paths and feed entries on expired strict permission, and local history and feedback on hard close. Source and installed recordings tests 46/46; backup `snapshot-recheck-20261029T031641Z`. Ten metadata-only live polls: history 10/10 visible, raw 0/10, no errors.
- [x] Full final ambient suite 921/921; panel unchanged from 284/284 build.

# Rule dialog scope — review 2026-10-28

- [x] Invalidate in-flight local-rule responses and close open rule modals on access loss or failed polling. Poll in the modal event-loop mode. Synthetic panel 289/289, including a running modal closed by a failed poll. Installed with backup `rule-scope-panel-20261029T032258Z`; panel hash matches and process runs. Python source unchanged since 921/921.
- [x] Close editable rule dialogs on strict dialogue-lease loss even when local history is visible; final bundled panel 290/290, installed binary matches, backup `rule-scope-panel-v4-20261029T032433Z`.

# Playback generation — review 2026-10-28

- [x] Added synthetic close/reopen races for capture and dialogue gates during playback conversion; generation change denies the result even after permission returns. Source and installed recordings suites 47/47; no runtime install required.
- [x] Full ambient suite 922/922 with generation-race coverage.

# Stop during snapshot — review 2026-10-28

- [x] A red/green synthetic regression covers stop starting while a panel snapshot is assembled; suppress preview and report recording disabled before returning. Source and installed recordings tests 48/48; backup `stop-snapshot-20261029T033023Z`.

# Stop during playback — review 2026-10-28

- [x] Red/green synthetic conversion test covers stop before gate invalidation; strict raw access now checks stop_event. Source and installed recordings tests 49/49, backup `stop-playback-20261029T033214Z`.
- [x] Final full ambient suite 924/924; panel unchanged since its 290/290 verification.

# Preserve Recordings during raw lease loss — review 2026-10-28

- [x] Red/green panel test verifies that raw-only access loss retains rows, expanded session and selected transcript without waiting for a reload, while stopping playback, removing paths and invalidating pending media replies. Hard closes and failed polls still clear. Panel 291/291, installed tested binary, backup `history-preserve-panel-20261029T033850Z`; Python unchanged since 924/924.

# Dictation late endpointer — review 2026-10-28

- [x] Red/green synthetic race prevents a pre-start Smart Turn callback from restoring old audio into a new dictation. Source and installed dictation 31/31, listening 37/37. Installed only listening.py; backup `dictation-endpoint-20261029T034156Z`.
- [ ] Owner live dictation verification remains open; UI command latency and capture timestamp jitter limit the physical click boundary.
- [x] Final full ambient suite 925/925; panel unchanged from 291/291 verification.

# Owner-local permission audit — review 2026-10-28

- [x] Audited history, raw/playback, local navigation/speech, feedback/rules, protected actions and transmission boundaries against DEC-097; see VERIFICATION. No identity success is forged, and strict checks remain for media and operations with privileged or external effects. Current installed hashes match; final Python 925/925 and panel 291/291.
- [ ] Separate owner-reported dictation still requires live user confirmation; UI command and sample timestamp latency remain a limitation.

# Open recordings content — review 2026-10-28

- [x] Recorded owner screenshot/report as MarkView BUG-012; reproduced changing session anchors with synthetic tests and kept prior media permission and session controls.
- [x] Show actual results first with an all-recordings toggle; open the first child on one click, keep it on refresh, report pending analysis and errors. Source and installed recordings 53/53; bundled panel 297/297; scoped backup `recordings-open-20261029T041624Z`.
- [ ] Owner verification of real panel content and separately reported dictation remains open.
- [x] Final full ambient Python suite 929/929; installed recordings module and 297/297 panel match tested artifacts.

# History selection and useful summaries — review 2026-10-28

- [x] Owner reported that opening works but refresh loses selection. Synthetic panel regressions cover periodic polls and raw-permission recovery; installed panel backup `selection-fix-panel-20261029T042435Z`.
- [x] Owner reported long records lack a summary and conclusions; recorded as MarkView BUG-013. On-demand local session and day summaries use bounded stored facts/text, disclose partial coverage, and cancel on hard scope loss; no external transmission or stored summary.
- [x] Scoped installation backup `local-summaries-20261029T043138Z`; source and installed summary tests 13/13, panel 300/300, complete ambient suite 942/942. Synthetic local model and empty-date live command passed.
- [ ] Verify the installed controls and usefulness with the owner on real history; no private history content was inspected by the agent.

# Summary progress and missing images — review 2026-10-28

- [x] Owner reports no useful summary and no images. Real storage metadata shows 109 preserved camera/screen media rows; current raw-file permission is false. Image contents were not inspected.
- [x] A synthetic 8,000-character local-model request took 9.7 seconds for one chunk; a long day may take many chunks before final output. First-fragment progress is now displayed in the detail pane with a clear incomplete label; hard-close cancellation hides it. Source and installed focused tests 15/15; bundled panel 302/302. Installed only summary module and panel, backup `summary-progress-20261029T044644Z`.
- [x] Owner explicitly chose local viewing of saved camera/screen frames without automatic identity confirmation; recorded as MarkView DEC-098. Installed local_ui.py, history_summary.py and panel, backup `stored-frames-20261029T045354Z`; metadata-only live check shows 109 camera stills available, history visible, strict raw access false. Source and installed frame tests 6/6, summary tests 16/16, bundled panel 306/306.
- [x] Full ambient suite 951/951; summary focused tests rerun after the defensive metadata change, 16/16.
- [ ] Owner verification of visible images and useful summaries on real records remains open; actual contents were not inspected.

# Two red rows in the Schedule panel — review 2026-11-02

- [x] `semantic-reindex-nightly` red: status poll timeout (0.5 s) was below the ambient service's real latency (~1 s). Red/green regression test for a 1.2 s answer; timeout is now `STATUS_TIMEOUT = 4.0`. Knowledge-source tests 20/20. Installed only `lib/knowledge_sources.py`, backup `quiet-timeout-20261102T1930`.
- [x] Complete rebuild verified: forced full rebuild (index metadata mismatch) finished 2026-11-02 21:51 with scanned=2660 reindexed=2627 skipped=0, 45,159 chunks in 98.6 minutes, then published. It ran on the old code (before the exclusions below).
- [x] Owner asked to exclude generated folders and files. `GENERATED_DIRECTORIES` (node_modules, .git, .venv, venv, __pycache__, .next, .nuxt, .cache, .pytest_cache, .mypy_cache, .tox, site-packages, bower_components) is excluded in `knowledge_sources.excluded_directory`; base64 data URIs are replaced before chunking in `embeddings._index_one`. Not touched: the 715 `managed_by: ai-butler` research notes (research dedup depends on them). Tests: butler-core 415 + 2 new, all green.
- [x] Found and fixed a data-loss bug in the prune step: notes evicted to iCloud (disk 98-99 % full) were pruned as deleted (index fell from 2660 to 1275 files). Prune now keeps evicted notes (`eligible(..., keep_evicted=True)`); red/green test added. Installed `embeddings.py` and `knowledge_sources.py` (backup `backups/generated-exclusion-20261102T2152`).
- [x] Recovery run: downloaded 1770 evicted notes (32 MB), 1272 were evicted again within minutes; incremental reindex re-embedded the 498 that were local. Index now 1773 files, 31,510 chunks, built 22:21. The scheduler's manual run of `semantic-reindex-nightly` finished `ok` (scanned=652, 3.2 s) and the panel row is `ok`.
- [x] Index complete 2026-11-03 00:06: after the forced reboot the disk had 158 GiB free (12 before), all 1003 evicted notes downloaded in 166 s and stayed local, and an incremental run finished with scanned=3048 unchanged=1774 reindexed=1274 skipped=0 (49,456 chunks). The eviction will return if the disk fills up again; the prune fix keeps the index intact when it does.
- [ ] A full rebuild (model change) would drop every evicted note from the index, because it cannot read them. Not changed; needs a design decision.
- [x] `Back Burner · Sirius Art` shown as paused while active: an unreadable brief became an empty status. `read_brief` retries and returns `unreadable`; panel row shows `unknown` with its own message and run refusal. Back Burner tests 165/165, ambient management tests 40/40. Installed `lib/backburner.py` (backup `brief-unreadable-20261102T1932`) and `schedules.py` (backup in `~/.local/share/butler-ambient/backups/`).
- [x] The ambient service was restarted at 20:11:52 and runs the new `schedules.py`; the live panel data shows `Back Burner · Sirius Art` as `scheduled` (checked 22:2x).
- [ ] The trigger of the 19:24 pause label was not caught in the act (the same code computed `scheduled` two minutes later). Watch for `status is unreadable` in `logs/backburner.jsonl` and the panel.
- [ ] The ambient service answering a status call in ~1 s is itself a symptom of CPU starvation (service at 360 % CPU, panel log shows repeated `ui-state failed: timeout`); not addressed here.
- [x] Display stutter (BUG-014, reopened) — ROOT CAUSE FOUND AND FIXED 2026-11-02 23:45. Measured on the Jabra output (ScreenCaptureKit tap of the system audio, compared with the file's own decoded audio): dropouts start at the same media positions in every run (168.7 s, 172.8 s, 174.9 s, 177.1 s, 188.7 s ...), before and after a reboot with no swap and 87 % free RAM, so the cause is the file, not load. The episode is a stream-copy concat of scenes whose narration ends 0.1-0.46 s before the video; the concat demuxer stretches the last audio packet of each scene over that gap (45 stretched packets, 586.4 s of samples on a 596.1 s timeline). Apple's player accumulates the mismatch, drops audio from about the third minute and is fully silent from 360 s. A copy re-encoded with `aresample=async=1` played 10 minutes with zero dropouts (correlation 0.97-0.99 throughout).
- [x] Fix in `~/.openclaw/workspace-butler/lib/news_video.py` (backup `backups/news-video-audio-pad-20261102T2333`): `SCENE_AUDIO_FILTER` pads every scene's narration to the scene length (`apad`, all 4 encoders); `_concat_scenes` copies video and re-encodes audio once with `CONCAT_AUDIO_FILTER = aresample=async=1:first_pts=0`; `_check_audio_timeline` refuses an episode with a stretched packet instead of publishing it. Tests: 3 new in `tests/test_news_video.py`, both mechanism tests proven red without their fix; file 28/28 green (the demo episode renders through the new concat).
- [x] The published `~/.openclaw/media/daily-2026-11-02-evening.mp4` was replaced with the corrected copy (0 stretched packets; original in the backup folder's `media/`). Only one daily file existed in the media folder.
- [x] Verified on the real path 2026-11-02 23:49-23:59: a video card with the corrected file was sent to the Display through `butler_display` (as `butler-show-news` does), Butler.app's AVPlayer played it on the Jabra, the system output was captured for the whole 596 s: zero dropouts, correlation 0.996-1.000 with the file's own audio in every 30 s window; the owner confirmed by ear («Кажется работает»). The evening run's `render/episode.mp4` (source for `butler-show-news`) was also replaced with the corrected copy (backup in the same backup folder, `runs/`). Still open: the pipeline fix itself is proven on the demo render and unit tests; the first real render with the new code is the next nightly episode. Every earlier episode copy under `media/butler-news/` (10-27 to 11-02 morning), `butler-news-2026-10-28-evening-hq.mp4` and `lecture-meic-20261030.mp4` carry the same defect (37-57 stretched packets) and were left as they are. If a YouTube copy of the evening episode was uploaded, it carries the defect too.
- [ ] Earlier capture sessions (176 s, 157 s) were shorter than the onset, and the silent 10-minute probe measured the player clock, not the output: both missed the bug. Recipe that found it: play with sound, capture the system output, compare envelopes with the file's own audio per 30 s window.
- [ ] Forced reboot 23:06 (black screen): cause not found in the logs (no panic, no jetsam lines; a shutdown-stall report only). Before it: swap 10.6 of 12 GB used, 12 GiB disk free, load 48. After it: 158 GiB free, Ollama.app autostarted and took :11434 (see memory note).

# Codex workers could not reach butler-core — review 2026-11-07

Report: «PermissionError: [Errno 1] Operation not permitted — worker не получил доступ к сокету butler-core. Нужна повторная обработка с доступом к core.» (inbox classifier, 944 messages pending).

- [x] Root cause: `config/ai-settings.json` (owner Settings, 2026-10-30) routes classify, curate, news, research (and code/review/tests/video) to Codex. `dispatch.py` starts Codex with `--sandbox workspace-write`, whose macOS seatbelt denies `connect()` to `~/.local/share/butler-core/core.sock`; every `butler-*` CLI (recall, people, task, daily, notify) fails on its first call. Scope: every Codex-backed dispatch since at least 2026-10-28 (classify, curate, news, research all show `Operation not permitted`); Claude-backed retries (e.g. 20261106-220405) worked.
- [x] Reproduced before changing anything: `codex exec --sandbox workspace-write` + a bare `connect()` probe → `PermissionError`; with `-c sandbox_workspace_write.network_access=true` → connect OK.
- [x] Narrow alternative checked and rejected: `permissions.*.network.unix_sockets` is accepted by codex 0.167.0 but never reaches the macOS policy (openai/codex#25416). Options put to the owner; chosen: «Codex + network_access».
- [x] Fix (installed `lib/dispatch.py`, backup `backups/codex-core-socket-20261107T1302`): `CODEX_CORE_SOCKET_OVERRIDE = "sandbox_workspace_write.network_access=true"` added to the Codex argv in `_build_command` only; Claude argv and the filesystem sandbox are unchanged.
- [x] Tests: `tests/test_dispatch.py` — fake backend now records its argv; `test_codex_workers_may_connect_to_the_core_socket` was red (`'-c' is not in list`) and is green; `test_claude_workers_get_no_codex_sandbox_override` guards the other backend. File 17/17 (was 15).
- [x] Verified on the real path: argv built by the installed dispatcher + a live `codex exec` → `CONNECT_OK` (was `PermissionError`).
- [x] Re-processing: classifier started through the cron's own command, dispatch `20261107-130318-74062c` (Codex/gpt-6.1-sol). Result (2026-11-07 13:03-13:08, exit 0, 0 × `Operation not permitted`): 56 messages processed, pending 944 → 888 (the older-than-3-days backlog); core shows 9 × `knowledge.recall`, 8 × `vault.write` (People, Daily Digest, VIVAA, Tasks mirrors) and 1 × `todoist.create` succeeded; the files exist in the vault. Full butler-core suite 419 tests: 418 OK, 2 skipped, 1 error unrelated to this change (`markdown_it` is not installed in the system python3; `test_backburner_workspace.DisplayCardTest`).
- [ ] Trade-off accepted by the owner: Codex workers that read untrusted content (inbox, news) now have outbound network inside the sandbox, as Claude workers (`bypassPermissions`) already did. Revisit when openai/codex#25416 is fixed: switch to a socket-only allowance.
- [ ] Not changed: the repo copy `implementation/news-video/live-patches/lib/dispatch.py` is a stale partial (876 lines vs 1194 installed); the installed file is what `test_dispatch.py` exercises.
- [ ] Not changed: 888 inbox messages older than the 3-day window stay unprocessed (outside the classifier's scope, noted by the 2026-11-06 22:04 run).
- [ ] Open (not built, needs approval): nothing alerts when a dispatch ends `done` but its output says `Operation not permitted`/`Blocked`; this went unnoticed from 2026-10-28 to 2026-11-07.

# Restore services, continuous monitoring stays off — review 2026-11-09

Request: the owner had switched services off to save memory; bring everything back except continuous audio/video capture and its analysis.

- [x] Audit first (nothing assumed): since the reboot of 2026-11-07 11:04 gateway, butler-core (all 16 scenario switches true), tg-userbot, ngrok, both Ollamas (:11434 embeddings, :11435 dialogue), 17 OpenClaw cron jobs, Telegram butler and WhatsApp were already running. The only thing down was the ambient service (`com.boris.butler-awareness`): `service-exit.json` exit 0 at 2026-11-09 10:33 local, the dialogue Ollama access log stops at 10:33:34. That service also hosts the panel, Display, schedules, local history and dictation.
- [x] Trap found before starting: the stored settings had `enabled=true` + `continuous_archive=true`, and `service.py:48` restores `gate.enabled` from `enabled` at start, so a plain bootstrap would have resumed camera/microphone/screen capture and analysis (and a 616 661-row unanalysed backlog exists). `_capture_loop` opens no input while `gate.enabled` is false; `archive.enabled = gate.enabled and continuous_archive`; `analysis_tick` returns unless the policy permits.
- [x] Done in this order: (1) settings backup `scratchpad/ambient-settings-before-2026-11-09.txt`, (2) with the service stopped, `UPDATE settings SET value='false' WHERE key='enabled'` (the row `butler-ambient pause` writes; `continuous_archive` preference left as the owner had it), (3) `launchctl bootstrap gui/501 …butler-awareness.plist`.
- [x] Verified live: `status` → `enabled:false`, reason `owner-paused`, camera/microphone/screen/system-audio `paused`, `archive.enabled:false`; no `butler-audio`/`butler-screen`/ffmpeg process; 0 new files under `raw/` and `preserved/` in the first 4 minutes; CPU 0 % at idle. Panel (Butler.app), whisper-server (dictation) and the dialogue model are up. Cost of the restored workers: ≈ 6.9 GB llama-server (qwen3.5:9b) + 3.2 GB voice-python + 0.6 GB whisper; free+inactive ≈ 61 GB, swap 0.
- [ ] Owner decision pending: Telegram account `tetyana-dyck` is `stopped / not-running` and the gateway health-monitor loops "restarting (reason: stopped)" (known stuck state, see memory `openclaw-channel-stuck-stopped`). Only `openclaw gateway restart` heals it; not run because it interrupts the live butler Telegram/WhatsApp sessions.
- [ ] Note for the owner: the panel's «Возобновить» (resume) writes `enabled=true` again and, with `continuous_archive=true`, restarts full capture. To make monitoring impossible by accident, set `continuous_archive` to false in the panel settings (not done: his call).
- [x] Gateway restarted 2026-11-09 21:38 on the owner's word, after waiting for two cron runs to finish (bamberg-news 21:00 and daily-analysis-evening 21:30, so nothing was killed mid-run). Result: Telegram butler and tetyana-dyck `running, connected`, WhatsApp `healthy`, no more `health-monitor: restarting (reason: stopped)` lines.

# Dictation as its own microphone session — plan 2026-11-09 (DEC-049, approved by the owner)

Problem: «Диктовать» is refused during Pause («Наблюдение на паузе: нажмите «Продолжить»…») because dictation borrows the hearing path, which is fed by `_capture_loop` (camera + microphone together) and gated by `gate.enabled`. Owner: «Я хочу просто подиктовать». Correction of my earlier offer: the "120 s limit" I named does not exist (`TOTAL_LIMIT` is only used by tests; dictation never auto-stops today), so this change adds explicit safeguards.

Design (smallest change that keeps the hearing-path dictation untouched while observation is on):
- `sensing.MicrophoneInputs(Inputs)`: opens only the audio helper (no camera/screen), 120-second queue, `close(flush)` delivers the last partial second; reuses helper health parsing, restarts and FFmpeg fallback.
- `dictation_capture.DictationCapture`: reader/worker thread; VAD segmentation with the existing static helpers (`Listening.speech`, `Conversation._silence_tail`); resident Whisper `service.listening.model.transcribe(wav, token)` (phantom + confidence filters stay inside); text goes only to `Dictation.hear`. Nothing stored: no media row, transcript, feedback, event text.
- `Dictation`: when `gate.enabled` is false `start()` opens the own session; `listening()` stays False for it (the hearing path must never claim its words); safeguards: 120 s without recognised words, panel stopped polling for 15 s, 20 min total, text limit, resume, owner voice setup, service stop; mic closes promptly on stop/abort.
- Out of scope: Swift panel (no UI change), drafts while speaking in this mode, the hearing-path dictation when observation is on.

Steps:
- [x] Tests first (red): `tests/test_dictation_session.py` — Dictation own-session state machine with a fake capture, DictationCapture with a fake microphone (segmentation, flush on stop, muted/no-sound/ASR-failure paths, abort cancels recognition), MicrophoneInputs with a stub helper process (one process only, blocks, flushed tail); update `test_dictation.py` "paused" case (no longer a refusal). — done 2026-11-09: 48 tests in the new file (state machine, capture worker, microphone input, helper-restart race), the «paused» refusal case removed from `test_dictation.py`; confirmed red first (ImportError), and the race test red without the fix (mutation check).
- [x] Implement `sensing.MicrophoneInputs`, `dictation_capture.py`, `dictation.py` changes; green: dictation tests, then the full ambient suite. — done: dictation tests 79 OK with ResourceWarning as error; full ambient suite 1030 OK.
- [x] Docs: CHANGELOG, VERIFICATION, README paragraph, version 0.12.4; DEC-049 recorded in MarkView (butler-conversational-display) — done, VERIFICATION lists what is NOT proven live.
- [x] Narrow install of the 4 Python files with backup, restart ambient service keeping `enabled=false`; verify `status` still paused, no camera/screen helper, then a live dictation while paused (`ui-dictate start` + a spoken test phrase) and confirm no media/transcript rows were created. — installed 2026-11-09 (backup in the session scratchpad `runtime-backup-0.12.3/`); `enabled=false` verified before/after; `status` 0.12.4 owner-paused; only `butler-audio` ran during dictation and nothing remained after; no new media rows/files. The live phrase test was contaminated by the owner using the same panel (see VERIFICATION), so recognition of an agent-spoken phrase and the live panel-gone safeguard are NOT proven.
- [ ] Owner confirms with his own voice in the panel (cannot be proven by the agent).

## Review — dictation during Pause (2026-11-09)

- Result: «Диктовать» no longer depends on observation. Own microphone-only session while paused; hearing-path dictation unchanged when observation is on. Tests: 1030 OK; installed as ambient 0.12.4, observation still paused.
- Found and fixed in my own review before install: a helper that dies on its own as «Остановить» is pressed could be restarted after `close()` and keep the microphone open (red test, then fix).
- Not proven live: agent-spoken phrase recognition; live "panel gone" and 120 s / 20 min safeguards (covered by fake-clock tests only). The owner's own use (a 167-character dictation and a sent panel-chat message at 21:51:23) is consistent with the feature working, but only the owner can confirm.
- Open owner decision: set `continuous_archive=false` so that «Возобновить» in the panel cannot silently bring back full capture (left true for now).
- Process lesson: my live check shared the owner's running panel, so it started their microphone without warning and could not isolate the cases it was meant to prove (L-2026-11-09-02).

## Review — log audit and bug filing (2026-11-10)

- Request (dictated by the owner): check all logs, find the errors, create bugs for all problems.
- Method: three read-only audit agents (gateway/channels, cron + butler-core, crashes + ambient + system) plus my own spot-checks of the claims that drive the severity: ambient CPU delta, media table size/indexes, disk, the reindex guard in `lib/knowledge_sources.py`, approvals/deliveries/dispatch tables, the video dispatch files, gateway security flags. Tokens and the tunnel address were not printed.
- Filed in MarkView: BUG-016 (Telegram channel stuck, high), BUG-017 (relaxed gateway security behind a public tunnel, high, exposure NOT probed), BUG-018 (video worker false failure + cost 0), BUG-019 (nightly reindex fails while paused), BUG-020 (ambient CPU, media scans), BUG-021 (124 pending approvals), BUG-022 (uncertain Telegram deliveries), then low: BUG-023 (CLI-spawn log flood), BUG-024 (WhatsApp watchdog), BUG-025 (core-bridge warnings), BUG-026 (isolated agent failures), BUG-027 (log rotation/noise), BUG-028 (resource growth watch).
- Not filed here: crashes of MarkViewProbe (NSInvalidArgumentException in FindAX, 2026-11-10 03:45 and 11-09 18:31) and of the `t`/`qabugs` QA binaries in /tmp (Swift traps in mappingChecks/filerChecks/diskChecks, duplicate dictionary key in `drafts`) belong to the MarkView project, not Butler. Apple's SFA-CloudServices diag and the Google Drive os_fault are system noise.
- No Butler component crashed or restarted; ambient healthy since 21:50, observation still paused.
- Disagreement between agents resolved by measurement: data volume is 94% full with 55 GiB free (not a trend claim).
- Nothing was fixed in this pass; every bug waits for the owner's approval of a fix plan (global rule: no quick fixes).


## Review — fix batch BUG-018…027 (2026-11-10)

Branch `fix/ops-log-audit-2026-11-10` (from `chore/pending-work-2026-11-10`). Nothing pushed or merged. butler-core 0.18.0 and ambient 0.12.5 were deployed on 2026-11-10 (section "Deployment" below). One commit per fixed bug; reports have `branch:` and a "Fix" or "AI fix attempt" section; no status was changed except BUG-024 back to `open`.

| Bug | Outcome | Commit |
| --- | --- | --- |
| BUG-019 nightly reindex vs. paused observation | fixed; cron message edited live (backup) | f0d4700 |
| BUG-022 uncertain deliveries | fixed: approvals resent once, others listed in the daily digest | 9a29058 |
| BUG-021 approvals never answered | fixed: daily reminder + expiry after 7 days (89 operations end on first run after deploy) | 5378a01 |
| BUG-018 worker finished but never exits | fixed in the repo copy of `dispatch.py` (resynced first, 249b2a2); not installed live | d9f5c57 |
| BUG-023 panel polled the OpenClaw CLI | fixed: cached listings; stray `memory-core` config removed live (backup) | c2a2e41 |
| BUG-025 bridge noise | partly: dormant in CLI processes, outage logged once; backup-window slowness unconfirmed, `rpc.slow` diagnostic added | d4a8974 |
| BUG-027 log growth | partly: readiness cache (designed 360 → ~12 probes/h; live after deploy still ~180-240/h, a second source is not found) and copy-truncate rotation; `AVPlayerView` noise not reproduced, no Swift change | fab768f |
| BUG-026 isolated failures | partly: (6) fixed — Todoist `note_add` was refused every time, comments now use `POST /comments`; (1) cron failure alerts enabled live (backup); (2)-(5) not fixed | 0b51a0e |
| BUG-024 WhatsApp watchdog | not fixed: thresholds are hard-coded in OpenClaw's extension, no config key; status `open` | — |

- To take effect: butler-core deploy (BUG-021/022/025/026), butler-ambient deploy (BUG-023/027), install the repo `dispatch.py` into the workspace (BUG-018), gateway plugin reload (BUG-025).
- Live edits outside git, all with backups and recorded in the reports: cron job `semantic-reindex-nightly` message, `~/.openclaw/openclaw.json` (`plugins.entries.memory-core.config` removed; `cron.failureAlert` + `cron.failureDestination` added).
- Unverified: a real cron failure alert arriving on Telegram; whether the three unexplained bridge timeouts (two fell in backup windows) come from the `/bin/ps` caller lookup (BUG-025); whether messages are lost on WhatsApp reconnects (BUG-024).
- Process notes: (a) a test double that is more permissive than the service hides bugs — the Todoist fake accepted `note_add` for weeks; measure the service, then pin the fake to it. (b) "Isolated" failures should be counted over the whole history before being called isolated: 4 of 4 comments had failed, not 4 of many. (c) Two reports contained numbers I corrected after checking (BUG-018: 9 of 20, BUG-027: 360/h measured vs 330/h reported).
- Open owner decisions: BUG-026(4) replay of dropped wakes (nothing reads `pending-wakes.jsonl`); BUG-024 options (accept, extension patch like the ghost patch, or an upstream request); `continuous_archive=false` from the earlier dictation work.

### Deployment (2026-11-10, owner: «делай деплой butler-core и ambient»)

- Release commit ff24a1d (versions 0.18.0 / 0.12.5, `lib/process.js` added to `BRIDGE_FILES` with `tests/test_bridge_staging.py`). Tests before deploy: core 462 OK, bridge JS 16 pass, ambient 1059 OK.
- butler-core: backup of the installed runtime in the scratchpad; `deploy.py --no-restart` (no config activation, no failed-queue import), then `launchctl kickstart -k`. Daemon answers 0.18.0 in 14 s, active config v14, Back Burner still enabled. The scheduler expired 89 approvals older than 7 days (85 vault.write_confirmed, 4 youtube.publish); 35 remain (0.8-6.8 days old). Digest `attention:2026-11-10` delivered at 10:50.
- ambient: narrow install of `__init__.py`, `components.py`, `service.py`, `logfiles.py` with backup; `settings.enabled` was false before and after; restart answers 0.12.5 with `owner-paused`; no camera/screen/FFmpeg process. `dialogue-ollama.log` 9.49 MB rotated to `.1` (live file 459 B).
- Later the same day, with the owner's answers: `dispatch.py` (BUG-018) and `knowledge_sources.py` (BUG-019) installed into `~/.openclaw/workspace-butler/lib` (backups in the scratchpad); OpenClaw gateway restarted (Telegram and WhatsApp back, no lastError) so the new bridge loaded: 0 bridge warnings in 5 CLI runs (BUG-025 verified).
- Still not exercised live: the BUG-018 worker end, the 03:30 reindex (BUG-019), Todoist comments (BUG-026), the approval resend (BUG-022).
- Finding: the BUG-027 probe noise is only partly gone. Cold `ui-components` = 2 probes, repeats = 0, but `/api/show` on :11435 still arrives ~180-240/h in the background. In an isolated service run `ui-state`, `ui-schedules` and `status` made no probe. Next step is to find the other periodic caller (not done).
- MarkView lifecycle: bugs are `fixing` (set by the owner at 14:54 UTC). The process (standard bug) needs a merged pull request and a published GitHub release before `fixed` can be requested; none exists, so no status was moved. BUG-024 is `open`.

## PLAN — BUG-016 / BUG-017 (2026-11-10, branch fix/gateway-security-and-channel-watchdog)

Owner answers are in each report's Clarifications. Order: BUG-017 first (config + tunnel), then BUG-016 (watchdog job).

BUG-017 — gateway exposure
- [ ] Reproduce: unauthenticated GET on the public URL (done: `/` 200 page, `/health` 200, `/v1/models` 401).
- [ ] `implementation/gateway-hardening/`: `ngrok-policy.yml` (allow only `POST /plugins/webhooks/tetyana-dyck-ci`, else 404), `verify_exposure.py` (live probe, stdlib), README (exposure model, install, rollback, accepted risk approve-all), test that parses the policy.
- [ ] Live, with backups: copy the policy next to the ngrok launch agent, add `--traffic-policy-file`, reload `ai.openclaw.ngrok`; webhook path must still reach the gateway (POST without secret -> gateway 401/403, not an edge 404), all other paths 404.
- [ ] Live, with backup + `openclaw config patch --dry-run`: `gateway.controlUi.allowInsecureAuth=false`, `plugins.allow` = the 15 plugins the gateway loads + `openai` (enabled entry). Restart the gateway only when no cron job is running; compare the "listening (N plugins ...)" line and check Telegram, WhatsApp, a model probe.
- [ ] One commit "BUG-017: ..."; add `branch:` to the report afterwards.

BUG-016 — channel watchdog (butler-core scheduler job, every 120 s)
- [ ] Reproduce on the current build: the health monitor cannot start a stopped channel (documented in the report and memory; a live stop is NOT staged on the owner's bot).
- [ ] Pure decision module + tests first: per-channel unhealthy-since, alert once after 10 min, restart only if gateway idle (no `runningAtMs` job) and not within 60 min of the last restart, recovery message, gateway-unreachable alert; state survives a core restart.
- [ ] Wire into `Core.start` next to `approval-expiry`; alerts through the existing delivery path; restart via `openclaw gateway restart` with an absolute path and a timeout; diagnostics for every decision.
- [ ] Full butler-core suite, CHANGELOG; one commit "BUG-016: ...". Deploy only on the owner's word.

### Review — BUG-016 / BUG-017 (2026-11-10, branch fix/gateway-security-and-channel-watchdog)

- BUG-017 fixed (653afc0): ngrok Traffic Policy lets only `POST /plugins/webhooks/tetyana-dyck-ci` through (probe: 6 of 7 checks red before, 7 of 7 green after); `allowInsecureAuth=false`; `plugins.allow` pinned to 16 plugins; gateway restarted at a quiet moment, channels back, same 15 plugins, 0 allowlist warnings. approve-all kept and documented. Backups: `ai.openclaw.ngrok.plist.bak-bug017-2026-11-10`, `~/.openclaw/openclaw.json.bak-bug017-2026-11-10`.
- BUG-016 fixed in the repo (5d0f685): channel watchdog in the butler-core scheduler. 485 tests OK. NOT deployed: needs a butler-core deploy (no config activation needed, the new section is optional).
- Lessons applied from the status reminder: reports got Clarifications and Fix sections as each commit landed; `markview_issue_context` read one id at a time.
- Not verified live: a real stuck channel, a real CI callback through the tunnel, a model call under the pinned `plugins.allow`.

