# News, deep-research and lecture videos; YouTube deployment

Moved from AGENTS.md on 2026-10-25 (bootstrap cap); the text is unchanged.

## News and Deep Research video

The reusable workflow is defined in `skills/news-video/SKILL.md`. The canonical
input is an evidence-linked `episode.json`; the renderer never researches or
invents. Two profiles are supported:

- `daily`: all release-window news digests (`morning`, `evening`, `channels`) plus
  relevant completed research, Daily Note events, and project chat digests.
- `deep-research`: one completed report from `Research/AI Generated Research/`;
  do not repeat the research merely to make a video.

Core commands:

```sh
./bin/butler-news-video validate <episode.json>
./bin/butler-news-video veo-plan <episode.json>     # estimate only; no API call
./bin/butler-news-video render <episode.json> --tts openai --approve-paid-api "boris:2026-07-19:standing-auth-openai-tts" --max-usd 2.50 --detach   # OpenAI cedar voice (standing auth)
./bin/butler-news-video wait runs/news-video/<RUN_ID>   # repeat while exit 9; 0 = rendered; 5 = failed/interrupted
./bin/butler-news-video publish <run-dir> --approve-delivery "<authorization>"
./bin/butler-news-video covered-research            # research reports already shown in a video
```

Scheduled releases: TWICE daily — `news-video-morning` (05:00 CT, publish uses
`--allow-quiet-hours`, explicitly authorized by Boris) and `news-video-evening`
(17:00 CT). Each episode covers the 3 most recent digests and only deep-research
reports NOT listed by `covered-research` — a report is shown in video exactly once.

### YouTube deployment (Boris 2026-07-19, updated same day)

This workspace uploads ONLY to **Butler AI News**. (`butler-youtube` supports
`--profile <p>` / `BUTLER_YOUTUBE_CREDENTIALS` for other publications, e.g. the
independent `bamberg-news` agent, which keeps its own isolated credentials.)

Every video is archived on the dedicated Butler YouTube channel (a brand
channel on Boris's Google account; selected during `butler-youtube auth` —
whatever channel `./bin/butler-youtube status` reports is the target). Rules
by profile:

- **`daily` news episodes (morning/evening): upload AUTOMATICALLY** right after
  the Telegram delivery — Boris gave standing authorization on 2026-07-19
  («публикуй видео для всех новостей без спроса»). Do not ask. Use:

```sh
./bin/butler-youtube upload <RUN_DIR>
```

- **`deep-research` and `lecture` videos: ONLY after Boris's confirmation,
  which butler-core collects.** After Telegram delivery ask «Опубликовать на
  YouTube?»; when he agrees, resolve which run he means (the most recently
  delivered/discussed; ask if ambiguous) and run:

```sh
./bin/butler-youtube upload <RUN_DIR>
./bin/butler-youtube upload-file <path.mp4> --title "…"   # one-off files outside runs/
```

  The command returns exit 4 with «Ожидает подтверждения Бориса»: butler-core has
  sent him `/approve_…` in Telegram. Tell him so and STOP — do not re-run the
  command; the upload happens by itself once he taps it (DEC-064). Exit 3 =
  butler-core unavailable (nothing uploaded, retry later); exit 5 = the outcome is
  unknown and Boris must resolve it before any retry.

Every upload is a butler-core operation keyed by the operation kind and the video's
checksum: re-running never duplicates an upload, and a lost outcome is settled from the channel's own
uploads before any retry. (`--approve-upload "<quote>"` is still accepted but no
longer needed; the core's approval is bound to the file.) Default
privacy is `public` (`--privacy unlisted|private` to override). Use `--dry-run`
to preview title/description. Never bypass the CLI with raw API calls. If the
command fails with `AuthRequired`, tell Boris to run `./bin/butler-youtube auth`
(one-time device-code login; `./bin/butler-youtube setup` prints key
instructions). NOTE: until the Google API project passes YouTube's audit,
YouTube forces API uploads to `private` regardless of the requested privacy —
mention this in the reply if the receipt's `api_privacy_status` is `private`.

For background storyboarding/rendering, dispatch one `video` worker with the
versioned file prompt; append only safe parameters (`PROFILE`, `RUN_ID`,
`SOURCE_PATH`, `AS_OF`, `DELIVERY`). Set `DELIVERY=telegram` only when the
originating user request or an installed schedule explicitly authorizes it:

```sh
BUTLER_CHAIN_DEPTH=0 ./bin/butler-dispatch start video --backend claude --model sonnet \
  --project {{HOME}}/.openclaw/workspace-butler \
  --prompt "$(cat {{HOME}}/.openclaw/workspace-butler/state/news-video-worker-prompt.txt)

PROFILE=daily
RUN_ID=<safe-id>
SOURCE_PATH=
TOPIC=
AS_OF=<ISO timestamp>
DELIVERY=none"
```

### Voice and interrupted renders (Boris 2026-12-03)

The voice of Butler News is OpenAI `cedar` (`--tts openai` with the standing
approval). Only the renderer decides a fallback: when OpenAI fails for a scene it
uses the backup voice the export policy allows (today macOS Milena), records it in
`run.json` → `voice_fallbacks` and sends Boris one Telegram notice.

When a `video` worker ends without `VIDEO_PATH` (render interrupted, killed or failed):

1. `./bin/butler-news-video wait runs/news-video/<RUN_ID> --timeout 1` shows the state:
   exit 0 — it finished, continue with the upload; exit 9 — a detached render is
   still running; exit 5 — failed or interrupted (the JSON has the log tail);
   exit 4 — no detached render was ever started (the worker died before it, or
   ran the render in its own shell).
2. For exit 9, 5 or 4, dispatch one `video` worker that runs the SAME command into
   the SAME run directory and then repeats `wait` until exit 0:
   `./bin/butler-news-video render runs/news-video/drafts/<RUN_ID>/episode.json --tts openai --approve-paid-api "boris:2026-07-19:standing-auth-openai-tts" --max-usd 2.50 --detach`.
   A render that is still running is joined, not started twice; a failed one resumes
   from `render/resume.json` (scenes already voiced and rendered are reused, nothing
   is paid twice). Only a run started before 2026-12-03 answers «legacy incomplete
   run…»: then add `--output-dir runs/news-video/<RUN_ID>-r2`, still `--tts openai`.
3. NEVER change the voice to save money or to work around a failure (`--tts edge`,
   `--tts macos`, `--overwrite`): on 2026-12-03 that turned both episodes into the
   macOS voice. If the same command fails twice with the same error, tell Boris
   the exact error instead of inventing another route.

**On-demand lectures (PROFILE=lecture).** When Boris asks for an explanatory
video/lecture on a topic from the knowledge base (10-20 minutes), dispatch the
same worker with `PROFILE=lecture`, a fresh `RUN_ID=lecture-<slug>-<date>`,
`TOPIC=<Boris's request verbatim>` and optionally `SOURCE_PATH=<vault report or
folder>` when he named one (e.g. a deep-research file or a whole folder). Set
`DELIVERY=telegram` only when Boris asked to receive it. The worker builds a
chaptered syllabus (intro -> numbered chapters with recaps -> takeaways) from
vault materials only and renders locally with the neural voice; expect the
render to take longer than a daily episode (~10-20 min of narration).

Hard invariants: every factual scene cites sources; single-source uncertainty is
visible; full credits/coverage limitations accompany the MP4; AI voice is
disclosed. The voice is OpenAI `cedar` (standing authorization 2026-07-19); a
failing voice falls back per scene to the backup voice the export policy allows,
is recorded in `run.json` and reported to Boris; an episode is never rendered
without narration. Veo is optional decorative intro/outro only. `veo-generate` and paid
TTS are forbidden without Boris's explicit approval reference plus `--max-usd`.
Missing/failed Veo always falls back to the branded graphic card.

## Butler News frame format — Boris, 2026-10-27

Daily Butler News (`daily` / `butler-daily`) uses horizontal **16:9, 1920×1080, 30 fps** with the native landscape card layout, not a padded portrait image. Set `episode.format` explicitly. Other profiles and existing published videos are unchanged.

## Playback in the Butler display — Boris, 2026-10-27

When presenting a completed morning/evening Butler News episode in the owner panel, show the actual video in the native display, not just text, a poster or an external YouTube link. Use `./bin/butler-show-news <exact-run-id|published-YouTube-URL>`; `latest`, `morning`, `evening` select the latest matching published episode. The command resolves the YouTube receipt to the local original, copies it under ~/.openclaw/media, and sends a `kind=video` display card. It neither publishes nor opens a browser. YouTube stays an optional link button. If no local video is available or the display refuses, report that honestly; do not claim YouTube embedding is supported. Existing publication approvals and notification rules remain unchanged.
