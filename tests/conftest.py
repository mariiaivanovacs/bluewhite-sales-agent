"""Тесты идут на отдельной базе bw_test в локальном Postgres из docker compose (порт 5442).
Все внешние системы в режиме mock."""

import os

import pytest
from sqlalchemy import create_engine, text

os.environ["INTEGRATIONS_MODE"] = "mock"
os.environ["CRM_MODE"] = "mock"
os.environ["MESSENGER_MODE"] = "mock"  # тесты не пишут в настоящий Telegram менеджера
os.environ["CRM_INLINE"] = "true"  # синхронизация с CRM сразу, без фонового потока
os.environ["OPENAI_API_KEY"] = ""  # тесты никогда не ходят в OpenAI (клиенты поддельные)
ADMIN = "postgresql+psycopg://bw:bw@127.0.0.1:5442/bw"
TEST = "postgresql+psycopg://bw:bw@127.0.0.1:5442/bw_test"
os.environ["DATABASE_URL"] = TEST


@pytest.fixture(scope="session", autouse=True)
def _db():
    from alembic.config import Config

    from alembic import command

    eng = create_engine(ADMIN, isolation_level="AUTOCOMMIT")
    with eng.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS bw_test WITH (FORCE)"))
        c.execute(text("CREATE DATABASE bw_test"))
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
                         "lead_facts, messages, channel_links, leads, kb_chunks RESTART IDENTITY CASCADE"))
    yield
