"""Переключатели, которые меняют из панели без перезапуска: аварийная пауза и ключ подписи входа."""

import secrets

from sqlalchemy.dialects.postgresql import insert

from app.db import session
from app.models import AppState
from app.settings import get_settings

PAUSE = "agent_paused"


def get(key: str) -> str | None:
    with session() as db:
        row = db.get(AppState, key)
        return row.value if row else None


def put(key: str, value: str, by: str | None = None) -> None:
    with session() as db:
        db.execute(insert(AppState).values(key=key, value=value, updated_by=by)
                   .on_conflict_do_update(index_elements=["key"], set_={"value": value, "updated_by": by}))


def paused() -> bool:
    """Пауза из настроек сервера главнее: её из панели не снять."""
    return get_settings().agent_paused or get(PAUSE) == "1"


def panel_secret() -> str:
    """Случайный ключ подписи входа: создаётся один раз и живёт в базе, а не в файлах."""
    with session() as db:
        db.execute(insert(AppState).values(key="panel_secret", value=secrets.token_hex(32))
                   .on_conflict_do_nothing())
        return db.get(AppState, "panel_secret").value
