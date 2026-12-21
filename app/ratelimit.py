"""Лимиты на посетителя: по IP в час и по лиду в сутки. Без вызова LLM при превышении."""

import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text

from app.db import session
from app.models import RateEvent
from app.settings import get_settings


def count(key: str, window: timedelta) -> int:
    with session() as db:
        return db.scalar(select(func.count()).select_from(RateEvent)
                         .where(RateEvent.key == key, RateEvent.created_at >= datetime.now(UTC) - window)) or 0


def hit(key: str, limit: int, window: timedelta) -> bool:
    """Записать событие и вернуть True, если лимит ещё не превышен. Счёт и запись идут под замком на этот ключ:
    двадцать одновременных запросов не проскочат мимо лимита."""
    with session() as db:
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 8160))"), {"k": key})
        since = datetime.now(UTC) - window
        n = db.scalar(select(func.count()).select_from(RateEvent)
                      .where(RateEvent.key == key, RateEvent.created_at >= since))
        if n >= limit:
            return False
        db.add(RateEvent(key=key))
        return True


def undo(key: str) -> None:
    """Вернуть последнюю попытку: верный пароль не расходует лимит ошибок."""
    with session() as db:
        last = db.scalar(select(RateEvent).where(RateEvent.key == key).order_by(RateEvent.id.desc()).limit(1))
        if last:
            db.delete(last)


def allow_ip(ip: str | None) -> bool:
    return not ip or hit(f"ip:{ip}", get_settings().rate_limit_per_ip_hour, timedelta(hours=1))


def allow_lead(lead_id: int) -> bool:
    return hit(f"lead:{lead_id}", get_settings().rate_limit_per_lead_day, timedelta(days=1))


def allow_letter_to(address: str) -> bool:
    """Письма с кодом на один адрес из всех разговоров вместе: чужой ящик не завалить через нашу форму."""
    key = hashlib.sha256(address.strip().lower().encode()).hexdigest()[:40]
    return hit(f"code-hour:{key}", 5, timedelta(hours=1)) and hit(f"code-day:{key}", 10, timedelta(days=1))
