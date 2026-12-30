# Рофл — Telegram-бот для групповых чатов

Агентный бот на Python 3.10+ (только стандартная библиотека). Хранит историю разрешённых групп в SQLite и отвечает только на явные обращения: «рофл», «бот», `@упоминание`, реплай на сообщение бота или команды `/rofl`, `/help`, `/reset`.

## Архитектура

- [`bot.py`](bot.py) — polling Telegram, сбор контекста и картинок (включая альбомы, стикеры и цепочки реплаев), агентный цикл (`agent-v3`, до 5 раундов / 8 вызовов инструментов), история SQLite и TTL-кэш результатов поиска/страниц.
- [`chat_context.py`](chat_context.py) — форматирование истории разговора и выводов инструментов.
- [`retrieval.py`](retrieval.py) — поиск через локальный SearXNG и безопасное чтение публичных веб-страниц (с защитой от SSRF, распаковкой gzip/deflate, поддержкой OpenGraph/JSON-LD, публичных постов `t.me/...`, YouTube oEmbed и опционального Reddit OAuth).
- [`delivery.py`](delivery.py) — надёжные очереди `telegram_inbox` и `telegram_outbox` с защитой от потери сообщений и двойных отправок при рестартах.
- [`compose.yaml`](compose.yaml), [`Dockerfile`](Dockerfile), [`searxng/config/settings.yml`](searxng/config/settings.yml) — единый Docker Compose стек (`bot` + `searxng`).

### Инструменты агента

| Инструмент | Назначение |
|---|---|
| `read_chat` | Пагинация назад по истории текущей темы чата (`before_id`, `limit`). |
| `search_chat` | Поиск по сохранённой истории и архиву ответов с базовым стеммингом русского языка. |
| `web_search` | Поиск в интернете через локальный SearXNG (кэш 24 ч, без платного fallback). |
| `read_url` | Чтение публичной страницы, поста `t.me`, видео YouTube или поста Reddit (кэш 48 ч). |
| `news` | Свежие заголовки Google News RSS за последние сутки (по запросу или общие). |

## Настройка (`.env`)

Скопируй `.env.example` в `.env` и заполни нужные переменные:

- `TELEGRAM_BOT_TOKEN` — токен бота.
- `ALLOWED_GROUP_ID` — отрицательные ID разрешённых групп через запятую.
- `OPENROUTER_API_KEY` + `OPENROUTER_MODEL` — основная модель через OpenRouter.
- `OPENAI_API_KEY` + `OPENAI_MODEL` (+ опционально `OPENAI_BASE_URL`) — прямой OpenAI API (приоритетнее OpenRouter).
- `WRITER_EFFORT` — уровень рассуждений (`none`, `minimal`, `low`, `medium`, `high`).
- `OLLAMA_URL` + `OLLAMA_MODEL` — локальный fallback без tool calling, если не заданы облачные модели.
- `SEARXNG_SECRET` — случайный секрет для контейнера SearXNG.
- `https_proxy` / `http_proxy` — прокси для Telegram, LLM API, Google News и `read_url`.
- `SEARXNG_PROXY` — отдельный прокси для контейнера SearXNG (опционально).
- `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_USER_AGENT` — OAuth-ключи Reddit API для чтения ссылок Reddit в `read_url` (опционально).
- `READ_ONLY=1` — только сохранять сообщения, ничего не отправлять.

Чтобы бот видел фон чата и обращения по имени, отключи Group Privacy в BotFather (`/setprivacy` → Disable). Чтобы собиралась статистика реакций (`--stats`), бот должен быть администратором группы.

## Запуск

### Docker Compose (основной способ)

```sh
BOT_VERSION=$(git describe --always --dirty) docker compose up -d --build
docker compose ps
docker compose logs -f bot
```

Данные (`history.sqlite3`, `bot.log`, `.bot.lock`) хранятся в `./data`.

### Локально

```sh
DATA_DIR=data python3 bot.py
```

## Утилиты и тесты

```sh
python3 -m unittest discover -v        # юнит-тесты (67 тестов)
DATA_DIR=data python3 bot.py --stats 14 # статистика ответов и расходов за 14 дней
DATA_DIR=data python3 bot.py --state    # состояние очередей inbox/outbox (включая unknown)
DATA_DIR=data python3 bot.py --replay <message_id> [runs]  # прогон без отправки в Telegram
DATA_DIR=data python3 bot.py --check    # проверка Telegram и модели
```

## Очереди и восстановление

- `telegram_inbox` сохраняет обновления и `offset` в одной транзакции до следующего `getUpdates`; сбой генерации откладывает повтор на 30 секунд.
- `telegram_outbox` сохраняет готовый ответ до отправки (`pending`) и квитанцию Telegram до записи в историю (`delivered`). При `HTTP 400` на HTML-разметке бот автоматически повторяет отправку обычным текстом. При сетевом сбое в момент отправки статус переходит в `unknown` (автопереотправка отключена, чтобы избежать дублей; список виден в `--state`).
- Завершённые записи старше 7 дней (`inbox`) и 30 дней (`outbox`) очищаются автоматически.
