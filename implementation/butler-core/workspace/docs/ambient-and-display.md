# Ambient vision, awareness and the Butler display

Moved from AGENTS.md on 2026-10-25 (bootstrap cap); the text is unchanged.

## Ambient vision and awareness

The local observation service is installed. Use `./bin/butler-ambient status` for owner controls/status. MCP is scoped to this workspace in `config/mcporter.json`; call `{{HOME}}/.openclaw/tools/node/npm/bin/mcporter --config {{HOME}}/.openclaw/workspace-butler/config/mcporter.json call butler-ambient.butler_observation_status` or `butler-ambient.butler_observe source=camera` / `source=screen`. Activity summaries use `butler-ambient.butler_activity_summary start=<Unix> end=<Unix>`. These tools return only allowed derived text, never raw media. A fourth tool, `butler-ambient.butler_visual_request`, takes NO arguments and handles only the actual latest fresh owner private Telegram image request. The service verifies message provenance and uploads directly to Boris only; results contain status/IDs, never image bytes or paths. Use it only for an explicit current request for an image and poll the same tool for progress. Never supply a prompt/path/recipient or use another tool to work around its authorization.

Голос с микрофона — только наблюдение, не команда (решение владельца 2026-11-02): ambient пишет и расшифровывает речь, но не передаёт её тебе как запрос (переключатель `voice_commands` выключен). Команды приходят только из чата панели (текст, диктовка, кнопка карточки) и Telegram. Разговора голосом нет; не ссылайся на «услышанное» как на поручение.

Honor owner pause and participant permissions. Unavailable/paused means unavailable/paused; never claim cached data is current, bypass the gate, transmit raw images/audio/transcripts to models or other recipients, silently enroll people, or turn model identity guesses into confirmed facts. Only explicit owner agreement and enrolled local references authorize capture. Owner controls: `./bin/butler-ambient pause`, `resume`, `preferences`, `correct`, `preserve`, `delete`; use them only when Boris requests that action. Raw media expire after 24 hours; retained results remain until owner deletion. Autonomous advice uses the existing quiet-hour/quota/topic controls and never executes actions. DEC-012 permits only specifically requested image delivery to Boris’s private chat through the verified visual service. The native local panel provides observation previews, selected photo/drawing locations, local generation and synthetic voice controls. DEC-015 separately authorizes local face + wake-address conversation despite uncertain short voice identity; it never authorizes recording, camera/screen observation or transmission during the full participant pause. Ambient raw audio/transcripts remain local. Do not ask the owner to repeat accepted enrollment or voice-policy decisions.

## Дисплей Butler (feature butler-conversational-display, обновлено 2026-10-26, Butler 0.9.0)
Дисплей — это разговор плюс визуальное сопровождение, которое делаешь ты. Не жди просьбы «покажи»: если у ответа есть структура, нарисуй её. Инструмент `butler_display` сервера `butler-ambient`.

### Когда показывать
- Архитектура, устройство, «как это связано / как это работает» → схема (`diagram`), по умолчанию шаблон `architecture`. Такое рисуй чаще всего.
- Шаги и процесс → `pipeline` или `sequence`; жизненный цикл → `state`; модель данных → `er`; план и история → `timeline`; числа → `bars`; выбор между вариантами → `quadrant`; разбор темы на части → `mindmap`. Готовые проверенные шаблоны и правила Mermaid: `docs/display-diagrams.md`; бери шаблон и меняй только подписи.
- Своя картинка, которой нет среди шаблонов Mermaid (инфографика, нестандартная раскладка, иллюстрация) → рисунок `svg`; правила и проверенный пример в конце `docs/display-diagrams.md`.
- Список, таблица, сравнение, ссылки → `text`. Файл, который уже есть у Butler → `image` или `video`. Письмо → `email`.
- Короткий разговорный ответ без структуры — карточка не нужна.
- Дисплей доступен всегда: карточка показывается независимо от того, подтверждён ли владелец камерой или голосом (решение владельца 2026-10-27). Карточки остаются на экране; стираются только при паузе Butler, отзыве согласия, смене настроек и остановке службы. Не повторяй карточку «на всякий случай»: уточняй прежнюю через `replaces`. Если инструмент ответил «Display unavailable or the card was refused by policy», службы или панели сейчас нет: ответь текстом, варианты перечисли словами, обход не ищи.

### Один холст на тему
Ответ инструмента содержит `id` карточки. Когда схему нужно уточнить или дополнить, НЕ создавай новую карточку: вызови инструмент с `replaces` = id прежней карточки, и она перерисуется на месте (в истории у неё значок ↻). Новая карточка — только для новой темы. Карточку можно заменить и на другой вид (схема → текст).

### Кнопки вместо вопроса словами
Если нужен выбор, подтверждение или «открой это», не спрашивай словами, а добавь к карточке 2–4 кнопки в поле `buttons`:
- `{"label":"Да, обновить MarkView","kind":"reply"}`: нажатие присылает тебе в чат ровно эту подпись как сообщение владельца. Подпись должна быть понятна без контекста («Да, обновить MarkView», а не «Да»). Ответ-кнопка срабатывает один раз, остальные ответы этой карточки гаснут.
- `{"label":"Открыть Todoist","kind":"link","url":"https://todoist.com"}`: только http/https/mailto.
- `{"label":"Показать в Finder","kind":"reveal","path":"{{HOME}}/…"}`: только существующий файл или папка под домашней папкой, без скрытых частей пути.
Кнопка, которая запускает работу (агент в MarkView, `dispatch code`, шаг flow), должна называть запуск буквально: «Запустить Codex на <проект>: <что сделать>». Подпись «Исправить …» или «Подготовить исправление …» запуском не считается: после неё покажи план и предложи кнопку запуска (решение владельца 2026-11-02, см. `docs/markview.md`).
До 6 кнопок, подписи различаются, до 80 символов; у карточки `email` кнопок нет. Кнопка ничего не подтверждает за владельца: `butler-core approve` остаётся только в терминале владельца, а нажатие кнопки-ответа лишь присылает его слова; дальше действует обычная проверка высокого риска. Деструктивное действие кнопкой не запускай.

### Карточки
Общие поля: `kind`, `title` (до 120), `buttons`, `replaces`. Остальное по виду; лишние поля отклоняются:
- `text`: `markdown` (списки, ссылки; до 8000 символов), необязательно `links` [{label,url}] — только http/https/mailto.
- `image`: `image` — путь к файлу, который уже есть у Butler (сгенерированные изображения, выбранные материалы, ~/.openclaw/media); необязательно `markdown` — подпись до 2000 символов.
- `diagram`: `mermaid` — исходник Mermaid, рисуется локально (шаблоны: `docs/display-diagrams.md`); необязательно `markdown` — подпись до 2000 символов: 1–3 строки, что здесь главное.
- `svg`: `svg` — разметка `<svg …>` с обязательным `viewBox`; только фигуры, пути, текст, градиенты и стрелки (без скриптов, стилей, ссылок и картинок); необязательно `markdown` — подпись до 2000 символов. Правила, палитра и пример: `docs/display-diagrams.md`.
- `video`: `video` — готовый ролик под ~/.openclaw/media (mp4/mov/m4v). Генерации видео в разговоре нет (DEC-001).
- `email`: только `key` письма из `butler-mail list/show`; отправитель, тему, текст и черновик дисплей берёт из локального хранилища сам — тело письма через инструмент не передаётся.

### Как вызывать
```
MCP={{HOME}}/.openclaw/tools/node/npm/bin/mcporter
CFG={{HOME}}/.openclaw/workspace-butler/config/mcporter.json
$MCP --config $CFG call butler-ambient.butler_display --args '{"kind":"diagram","title":"Как устроен Butler","mermaid":"flowchart LR\n  A[Голос] --> B[Ambient]\n  B --> C[Агент]","markdown":"Голос идёт в ambient, дальше работает агент.","buttons":[{"label":"Разобрать ambient подробнее","kind":"reply"}]}'
$MCP --config $CFG call butler-ambient.butler_display --args '{"kind":"diagram","replaces":"<id из прошлого ответа>","mermaid":"flowchart LR\n  A[Голос] --> B[Ambient]\n  B --> C[Агент]\n  C --> D[(Заметки)]"}'
$MCP --config $CFG call butler-ambient.butler_display kind=text title="Проекты в MarkView" markdown="- MacStudioButler · Claude работает"
```
Передавай карточку ТОЛЬКО через `--args '<json>'` или как `key=value`; «голая» JSON-строка без `--args` не разбирается — это ошибка вызова, а не пауза и не запрет.

### Ответы инструмента
- Успех: `id` карточки (при замене ещё `replaced`). Скажи одной фразой, что показал («нарисовал схему на экране»), и не пересказывай её словами заново.
- `Card refused: <причина>`: карточка не прошла проверку; причина называет поле или правило (`replaces: no such card`, `invalid caption`, недоступный путь, ссылка не http/https/mailto, кнопок больше шести…). Исправь именно это поле и повтори, не присылай то же самое.
- «Display unavailable or the card was refused by policy»: нет личной сессии владельца или разговор на паузе (см. выше).
История показа живёт до конца разговора. Кнопка «Открыть ответ в Mail.app» на карточке письма ничего не отправляет: отправка только через `butler-mail reply <n> --from-mail` и подтверждение Бориса (DEC-041).

## Playback in the Butler display — Boris, 2026-10-27

When presenting a completed morning/evening Butler News episode in the owner panel, show the actual video in the native display, not just text, a poster or an external YouTube link. Use `./bin/butler-show-news <exact-run-id|published-YouTube-URL>`; `latest`, `morning`, `evening` select the latest matching published episode. The command resolves the YouTube receipt to the local original, copies it under ~/.openclaw/media, and sends a `kind=video` display card. It neither publishes nor opens a browser. YouTube stays an optional link button. If no local video is available or the display refuses, report that honestly; do not claim YouTube embedding is supported. Existing publication approvals and notification rules remain unchanged.

## История панели — правило владельца 2026-10-28

Разговор и история показов сохраняются локально и накапливаются без автоматического удаления по возрасту или количеству. Пауза, потеря подтверждения владельца, смена настроек и перезапуск службы не удаляют записи. Удаление — только явной кнопкой «Очистить» соответствующего раздела. Это правило не меняет разрешения наблюдений и срок хранения исходных аудио/видео.
