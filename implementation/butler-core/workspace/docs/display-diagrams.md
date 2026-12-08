# Схемы на дисплее Butler (карточка `diagram`)

Файл создан автоматически из `diagram_templates.json` приложения Butler; не правь его руками.
Каждый шаблон ниже отрисован в настоящем окне Butler.app при проверке сборки: он разбирается и рисуется. Бери шаблон, меняй только подписи и узлы,
остальное (цветовые строки `classDef`, `UpdateElementStyle`, `%%{init}%%`) оставляй: они дают схеме цвета консоли.

## Правила
- Одна схема — одна мысль; 5–15 узлов. Больше — раздели на две карточки или сгруппируй узлы в `subgraph`.
- Подписи короткие, на языке владельца. Архитектура по умолчанию — шаблон `architecture`.
- В этих местах русский (и любой не-ASCII) текст ОБЯЗАТЕЛЬНО в кавычках, иначе схема не разберётся: подпись связи в `erDiagram` (`: "создаёт"`), подписи `x-axis [...]` в `xychart-beta`, оси и точки в `quadrantChart`. Заголовок `title` в `quadrantChart` без кавычек.
- Не поддерживается: `architecture-beta`, `block-beta`, `kanban`, `packet-beta`; клики по узлам (`click`) не работают. Не используй их.
- Исходник до 8000 символов. Если Mermaid не разобрал схему, владелец увидит текст ошибки и исходник; тебе это не сообщается, поэтому держись шаблонов.
- Дорисовка той же схемы — поле `replaces` с id прежней карточки, а не новая карточка.

## architecture
Components of a system and how they connect, grouped by role (the default for any architecture question).

```mermaid
flowchart LR
  subgraph You[Вы]
    Voice[Голос]
    Panel[Панель]
  end
  subgraph Core[Butler]
    Ambient[Ambient service]
    Agent[Агент]
    Vault[(Хранилище)]
  end
  subgraph World[Внешний мир]
    Cloud[Модель]
    Mail[Почта]
  end
  Voice --> Ambient
  Panel <--> Ambient
  Ambient --> Agent
  Agent --> Vault
  Agent -. подписка .-> Cloud
  Agent --> Mail
    classDef core fill:#143d2a,stroke:#7fbf92,color:#d6ffe0
    classDef ext fill:#14263d,stroke:#6fa8dc,color:#d6e8ff
    classDef store fill:#2a1440,stroke:#b38cdc,color:#ecdcff
    classDef warn fill:#3d2a14,stroke:#e0a458,color:#ffe9c9
  class Voice,Panel,Ambient,Agent core
  class Cloud,Mail ext
  class Vault store
```

## layers
A stack of layers, top to bottom (UI, services, data; levels of trust).

```mermaid
flowchart TB
  subgraph L1[Интерфейс]
    A1[Панель]
    A2[Голос]
  end
  subgraph L2[Сервисы]
    B1[Ambient]
    B2[Диспетчер задач]
  end
  subgraph L3[Данные]
    C1[(Заметки)]
    C2[(Память)]
  end
  L1 --> L2
  L2 --> L3
    classDef core fill:#143d2a,stroke:#7fbf92,color:#d6ffe0
    classDef ext fill:#14263d,stroke:#6fa8dc,color:#d6e8ff
    classDef store fill:#2a1440,stroke:#b38cdc,color:#ecdcff
    classDef warn fill:#3d2a14,stroke:#e0a458,color:#ffe9c9
  class A1,A2,B1,B2 core
  class C1,C2 store
```

## pipeline
Steps of a process with a decision and a failure path.

```mermaid
flowchart LR
  Start([Запрос]) --> Check{Разрешено?}
  Check -- да --> Work[Выполнить]
  Check -- нет --> Ask[Спросить владельца]
  Ask --> Check
  Work --> Done([Готово])
  Work -. ошибка .-> Fail[Сообщить и остановиться]
    classDef core fill:#143d2a,stroke:#7fbf92,color:#d6ffe0
    classDef ext fill:#14263d,stroke:#6fa8dc,color:#d6e8ff
    classDef store fill:#2a1440,stroke:#b38cdc,color:#ecdcff
    classDef warn fill:#3d2a14,stroke:#e0a458,color:#ffe9c9
  class Work,Start,Done core
  class Ask,Fail warn
```

## c4-context
Who uses the system and which outside systems it talks to (C4 level 1).

```mermaid
C4Context
  title Контекст системы
  Person(owner, "Владелец", "Говорит и печатает")
  System(butler, "Butler", "Личный ассистент")
  System_Ext(cloud, "Модель", "Подписка")
  System_Ext(mail, "Почта", "Mail.app")
  Rel(owner, butler, "Просит")
  Rel(butler, cloud, "Думает через")
  Rel(butler, mail, "Читает")
  UpdateElementStyle(owner, $bgColor="#143d2a", $fontColor="#d6ffe0", $borderColor="#7fbf92")
  UpdateElementStyle(butler, $bgColor="#143d2a", $fontColor="#d6ffe0", $borderColor="#7fbf92")
  UpdateElementStyle(cloud, $bgColor="#14263d", $fontColor="#d6e8ff", $borderColor="#6fa8dc")
  UpdateElementStyle(mail, $bgColor="#14263d", $fontColor="#d6e8ff", $borderColor="#6fa8dc")
  UpdateRelStyle(owner, butler, $textColor="#d6ffe0", $lineColor="#7fbf92")
  UpdateRelStyle(butler, cloud, $textColor="#d6ffe0", $lineColor="#7fbf92")
  UpdateRelStyle(butler, mail, $textColor="#d6ffe0", $lineColor="#7fbf92")
  UpdateLayoutConfig($c4ShapeInRow="2", $c4BoundaryInRow="1")
```

## sequence
A request travelling between actors over time.

```mermaid
sequenceDiagram
  autonumber
  participant O as Владелец
  participant P as Панель
  participant A as Агент
  O->>P: Вопрос
  P->>A: Запрос
  A-->>P: Ответ
  P-->>O: Карточка и кнопки
  Note over P,A: Подтверждение только в терминале
```

## state
Lifecycle of an object: states and the transitions between them.

```mermaid
stateDiagram-v2
  [*] --> Ожидание
  Ожидание --> Выполнение: запрос
  Выполнение --> Готово: успех
  Выполнение --> Ошибка: сбой
  Ошибка --> Ожидание: повтор
  Готово --> [*]
```

## er
A data model: entities and how they relate.

```mermaid
erDiagram
  OWNER ||--o{ TASK : "создаёт"
  TASK ||--o{ NOTE : "порождает"
  OWNER {
    string name
  }
  TASK {
    string title
    string status
  }
  NOTE {
    string path
  }
```

## timeline
A history or a plan along time.

```mermaid
timeline
  title Этапы
  Октябрь : Панель : Дисплей
  Ноябрь : Кнопки : Схемы
  Декабрь : Диагностика
```

## bars
Numbers to compare (sizes, counts, progress). Keep to 3-8 bars.

```mermaid
%%{init: {"themeVariables": {"xyChart": {"plotColorPalette": "#3ddc84"}}}}%%
xychart-beta
  title "Сообщения за неделю"
  x-axis ["пн", "вт", "ср", "чт", "пт"]
  y-axis "Штук" 0 --> 100
  bar [20, 45, 30, 80, 55]
```

## quadrant
Compare options on two axes (effort against value, risk against benefit).

```mermaid
quadrantChart
  title Варианты
  x-axis "Дёшево" --> "Дорого"
  y-axis "Мало пользы" --> "Много пользы"
  quadrant-1 "Делать"
  quadrant-2 "Планировать"
  quadrant-3 "Забыть"
  quadrant-4 "Спорно"
  "Кнопки": [0.3, 0.8]
  "Схемы": [0.5, 0.7]
  "Диагностика": [0.7, 0.6]
```

## mindmap
Break a topic down into parts, or sketch options.

```mermaid
mindmap
  root((Дисплей))
    Карточки
      Текст
      Схема
      Изображение
    Кнопки
      Ответ
      Ссылка
      Finder
    Холст
      Перерисовка
```


## Рисунок `svg`: когда Mermaid не хватает
Свой рисунок для инфографики, нестандартной раскладки или иллюстрации: карточка `{"kind":"svg","svg":"<svg …>…</svg>"}`. Схемы из узлов и стрелок лучше делать Mermaid; `svg` нужен для всего остального.
- Обязателен `viewBox` (например `0 0 800 450`). Ширину и высоту корня не задавай: размер выбирает панель.
- Разрешены только: `svg g defs linearGradient radialGradient stop rect circle ellipse line polyline polygon path text tspan title desc marker`. Скриптов, `style`, `class`, ссылок, картинок, `use`, анимации нет. Если что-то из этого есть, инструмент ответит «Card refused: …» с названием лишнего элемента или атрибута.
- Фон прозрачный: окно тёмное (#0b1410). Палитра (заливка / обводка / текст): основное #143d2a / #7fbf92 / #d6ffe0; внешний мир #14263d / #6fa8dc / #d6e8ff; хранилище #2a1440 / #b38cdc / #ecdcff; внимание #3d2a14 / #e0a458 / #ffe9c9. Текст и фигуры без `fill` панель красит в #d6ffe0.
- Стрелки: `<marker>` в `<defs>` и `marker-end="url(#arrow)"`. Ссылаться можно только на элементы этого же рисунка, вида `url(#id)`.
- Шрифт 14–22, подписи короткие, русский текст пиши как есть. Подпись под рисунком даёшь полем `markdown`.

Пример (проверенный: проходит очистку и рисуется):

```svg
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 300">
  <defs>
    <marker id="arrow" markerWidth="10" markerHeight="8" refX="9" refY="4" orient="auto">
      <path d="M0 0L10 4L0 8z" fill="#7fbf92"/>
    </marker>
    <linearGradient id="glow" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#143d2a"/>
      <stop offset="1" stop-color="#0f2418"/>
    </linearGradient>
  </defs>
  <title>Путь голоса</title>
  <rect x="30" y="90" width="200" height="120" rx="12" fill="url(#glow)" stroke="#7fbf92" stroke-width="2"/>
  <text x="130" y="145" font-size="22" text-anchor="middle">Голос</text>
  <text x="130" y="176" font-size="14" text-anchor="middle" fill="#7fbf92">микрофон и Whisper</text>
  <line x1="232" y1="150" x2="318" y2="150" stroke="#7fbf92" stroke-width="2" marker-end="url(#arrow)"/>
  <rect x="320" y="90" width="200" height="120" rx="12" fill="#14263d" stroke="#6fa8dc" stroke-width="2"/>
  <text x="420" y="145" font-size="22" text-anchor="middle" fill="#d6e8ff">Ambient</text>
  <text x="420" y="176" font-size="14" text-anchor="middle" fill="#6fa8dc">слух и панель</text>
  <line x1="522" y1="150" x2="598" y2="150" stroke="#7fbf92" stroke-width="2" marker-end="url(#arrow)"/>
  <circle cx="690" cy="150" r="70" fill="#2a1440" stroke="#b38cdc" stroke-width="2"/>
  <text x="690" y="145" font-size="22" text-anchor="middle" fill="#ecdcff">Агент</text>
  <text x="690" y="176" font-size="14" text-anchor="middle" fill="#b38cdc">решает</text>
</svg>
```
