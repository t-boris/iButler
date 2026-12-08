#!/usr/bin/env zsh
set -u

cd $HOME/.openclaw/workspace-butler || exit 1

RUN_ID="${1:-daily-2026-07-20-evening}"
EPISODE="runs/news-video/drafts/${RUN_ID}/episode.json"
RUN_DIR="runs/news-video/${RUN_ID}"
LOG="/tmp/${RUN_ID}-event-monitor.log"
LOCK="/tmp/${RUN_ID}-event-monitor.lock"

if ! mkdir "$LOCK" 2>/dev/null; then
  ./bin/butler-notify "🎬 Butler News: event-monitor уже запущен для ${RUN_ID}."
  exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT

footer() {
  ./bin/butler-tokens | sed -E 's/butler tokens — today: ([0-9.]+)K \(~\$([0-9.]+)\) · month: ([0-9.]+)K \(~\$([0-9.]+)\).*/butler · today \1k ~\$\2 · month \3k ~\$\4/'
}

scene_count() {
  ls "$RUN_DIR"/render/scenes/*.mp4 2>/dev/null | wc -l | tr -d ' '
}

scene_name_for_index() {
  local index="$1"
  jq -r ".scenes[$((index - 1))].id // empty" "$EPISODE" 2>/dev/null
}

notify() {
  local body="$1"
  ./bin/butler-notify "$(printf '%s\n\n%s' "$body" "$(footer)")"
}

if [ ! -f "$EPISODE" ]; then
  notify "⚠️ Butler News: не нашел episode.json для ${RUN_ID}."
  exit 1
fi

TOTAL="$(jq '.scenes | length' "$EPISODE" 2>/dev/null || echo 27)"
LAST="$(scene_count)"
notify "🎬 Butler News: eventing включен. Сейчас готово ${LAST}/${TOTAL} сцен."

./bin/butler-news-video render "$EPISODE" \
  --output-dir "$RUN_DIR" \
  --tts openai \
  --voice cedar \
  --approve-paid-api "boris:2026-07-19:standing-auth-openai-tts" \
  --max-usd 2.50 >> "$LOG" 2>&1 &

RENDER_PID="$!"
echo "render_pid=${RENDER_PID}" >> "$LOG"

while kill -0 "$RENDER_PID" 2>/dev/null; do
  COUNT="$(scene_count)"
  if [ "$COUNT" -gt "$LAST" ]; then
    while [ "$LAST" -lt "$COUNT" ]; do
      LAST=$((LAST + 1))
      SCENE="$(scene_name_for_index "$LAST")"
      [ -n "$SCENE" ] || SCENE="$(ls -t "$RUN_DIR"/render/scenes/*.mp4 2>/dev/null | head -1 | xargs basename 2>/dev/null)"
      notify "🎬 Butler News: готово ${LAST}/${TOTAL} сцен. Последняя: ${SCENE}."
    done
  fi
  sleep 5
done

wait "$RENDER_PID"
STATUS="$?"
COUNT="$(scene_count)"

if [ "$STATUS" -ne 0 ]; then
  notify "⚠️ Butler News: render остановился с exit ${STATUS}. Сейчас готово ${COUNT}/${TOTAL} сцен. Лог: ${LOG}"
  exit "$STATUS"
fi

if [ -f "$RUN_DIR/render/episode.mp4" ]; then
  notify "✅ Butler News: рендер готов, ${COUNT}/${TOTAL} сцен. Отправляю в Telegram и заливаю daily-выпуск на YouTube."
  ./bin/butler-news-video publish "$RUN_DIR" --approve-delivery "dispatch:20260720-173005-5c9fd3:authorized" >> "$LOG" 2>&1
  PUBLISH_STATUS="$?"
  ./bin/butler-youtube upload "$RUN_DIR" --approve-upload "boris:2026-07-19:standing-auth-news-videos" >> "$LOG" 2>&1
  YOUTUBE_STATUS="$?"
  if [ "$PUBLISH_STATUS" -eq 0 ] && [ "$YOUTUBE_STATUS" -eq 0 ]; then
    notify "✅ Butler News: Telegram delivery и YouTube upload завершены."
  else
    notify "⚠️ Butler News: видео готово, но publish/upload вернул ошибку. Telegram exit=${PUBLISH_STATUS}, YouTube exit=${YOUTUBE_STATUS}. Лог: ${LOG}"
  fi
else
  notify "⚠️ Butler News: render завершился без episode.mp4. Сцен готово ${COUNT}/${TOTAL}. Лог: ${LOG}"
  exit 1
fi
