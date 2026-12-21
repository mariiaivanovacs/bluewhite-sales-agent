"""Тесты идут на отдельной базе bw_test в локальном Postgres из docker compose (порт 5442).
Все внешние системы в режиме mock."""

import os

import pytest
from sqlalchemy import create_engine, text

os.environ["INTEGRATIONS_MODE"] = "mock"
os.environ["CRM_MODE"] = "mock"
os.environ["CALENDAR_MODE"] = "mock"
os.environ["MAIL_MODE"] = "mock"  # тесты не шлют писем, даже если стенд запущен с почтой
for _k in ("TELEGRAM_BOT_TOKEN", "MANAGER_BOT_TOKEN", "MANAGER_CHAT_ID", "ADMIN_PASSWORD",
           "MANAGER_PASSWORD"):
    os.environ[_k] = ""  # настоящие значения из файла настроек в тесты не попадают
os.environ["MESSENGER_MODE"] = "mock"  # тесты не пишут в настоящий Telegram менеджера
os.environ["CRM_INLINE"] = "true"  # синхронизация с CRM сразу, без фонового потока
os.environ["OPENAI_API_KEY"] = ""  # тесты никогда не ходят в OpenAI (клиенты поддельные)
ADMIN = "postgresql+psycopg://bw:bw@127.0.0.1:5442/bw"
DB_NAME = "bw_test" + os.environ.get("BW_TEST_DB", "")  # своя база у каждого потока (scripts/test.sh)
TEST = f"postgresql+psycopg://bw:bw@127.0.0.1:5442/{DB_NAME}"
os.environ["DATABASE_URL"] = TEST


@pytest.fixture(scope="session", autouse=True)
def _db():
    from alembic.config import Config

    from alembic import command

    eng = create_engine(ADMIN, isolation_level="AUTOCOMMIT")
    with eng.connect() as c:
        c.execute(text(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)"))
        c.execute(text(f"CREATE DATABASE {DB_NAME}"))
    from app.settings import get_settings
    get_settings.cache_clear()
    from app.db import reset_engine
    reset_engine(TEST)
    command.upgrade(Config("alembic.ini"), "head")
    yield


@pytest.fixture(autouse=True)
def _clean():
    from app.db import session
    with session() as db:
        db.execute(text("TRUNCATE traces, usage_ledger, rate_events, verification_codes, handoff_tokens, "
                         "lead_facts, messages, channel_links, leads, kb_chunks, kb_documents, app_state RESTART IDENTITY CASCADE"))
    yield
