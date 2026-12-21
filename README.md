# BlueWhite Sales Agent

AI-менеджер по входящим B2B-заявкам для маркетингового агентства. Агент ведёт лида в веб-виджете, Telegram и почте в одной общей ленте и отвечает по базе знаний со ссылками на источник. Он квалифицирует лида и ставит ему скоринг, создаёт сделку в CRM и записывает на звонок. Демо-проект: внешние системы по умолчанию работают на заглушках.

```mermaid
flowchart LR
  L[Лид: виджет / Telegram / почта] --> A[Агент<br/>фильтры, этапы, модель]
  A <--> M[MCP-сервер<br/>инструменты по ролям]
  M --> KB[(Postgres + pgvector<br/>база знаний, лиды)]
  M --> N[n8n] --> X[HubSpot, Cal.com]
```

## Требования

- Docker с Compose
- Python 3.12 и [uv](https://docs.astral.sh/uv/) (только для тестов и скриптов вне Docker)

## Установка

```bash
cp .env.example .env
docker compose up -d --build
```

Поднимаются `db` (pgvector, Postgres 16), `n8n` 2.50.16, `api` на `127.0.0.1:8160` и `bot` (Telegram). Миграции Alembic выполняются при старте `api`.

## Настройка

В `.env` хранятся только значения. В репозитории есть только имена переменных из `.env.example`.

| Переменная | Зачем |
|---|---|
| `OPENAI_API_KEY` | модель агента и эмбеддинги |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME` | Telegram-канал |
| `N8N_WEBHOOK_SECRET`, `N8N_ENCRYPTION_KEY` | подпись вебхуков и ключ n8n |
| `DB_PASSWORD` | пароль Postgres |
| `INTEGRATIONS_MODE` | `mock` (заглушки) или `live` (через n8n) |
| `LLM_DAILY_SPEND_LIMIT_USD` | дневной лимит расходов, после него агент встаёт на паузу |
| `RATE_LIMIT_PER_IP_HOUR`, `RATE_LIMIT_PER_LEAD_DAY` | лимиты сообщений |
| `AGENT_PAUSED` | аварийная пауза |
| `MAIL_MODE`, `MAIL_ADDRESS`, `MAIL_APP_PASSWORD` | почтовый канал: `mock`, `local` (тестовый сервер, см. `docs/mail.md`) или `gmail` (отдельный демо-ящик) |

Режимы отдельных интеграций задают `CRM_MODE`, `CALENDAR_MODE` и `MESSENGER_MODE` (по умолчанию `mock`).

## Быстрый старт

1. Заполнить базу знаний: обойти публичный сайт и `docs/faq_curated.md`, создать эмбеддинги.

   ```bash
   uv run python scripts/kb_ingest.py
   uv run python scripts/kb_search.py "цена GEO"
   ```

2. Открыть демо-страницу с виджетом: http://127.0.0.1:8160/demo
3. Открыть панель менеджера (лиды и ленты): http://127.0.0.1:8160/console
4. Посмотреть агента изнутри: http://127.0.0.1:8160/how (слои), `/trick` (кнопки атак), `/trace` (каждый ответ по шагам), `/evals` (проверка качества: типовые разговоры и цифры)

Сценарии CRM и календаря для n8n ставятся командой `sh scripts/setup_n8n.sh`. Токен HubSpot вводится вручную в n8n (Credentials). Для локальной проверки CRM есть поддельный HubSpot: `docker compose --profile dev up -d fake-hubspot`. Почтовый канал запускается командой `docker compose --profile mail up -d`.

## Устройство

| Папка | Что внутри |
|---|---|
| `app/` | FastAPI: цикл агента, фильтры, этапы продажи, скоринг, склейка каналов, трасса |
| `mcp_server/` | MCP-сервер с инструментами агента. Его можно подключить к Claude Desktop через stdio: `python -m mcp_server`, пример конфига в `docs/claude_desktop_config.example.json` |
| `channels/` | Telegram (aiogram 3) и почта |
| `web/` | виджет (`widget.js`), демо-страница, консоль |
| `prompts/` | системный промпт и памятка возражений |
| `agents/bluewhite_sales_agent.yaml` | конфигурация агента по 9 слоям |
| `n8n/` | экспорт сценариев CRM и календаря |
| `alembic/` | миграции БД |

## Документация

- [docs/stages_and_safety.md](docs/stages_and_safety.md): этапы продажи и проверки
- [docs/calendar.md](docs/calendar.md): запись на звонок
- [docs/mcp.md](docs/mcp.md): инструменты MCP

## Тесты

```bash
uv sync
uv run pytest
```

Внешние системы в тестах подменяются заглушками. Сеть и ключи для тестов не нужны.
