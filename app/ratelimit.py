"""Лимиты на посетителя: по IP в час и по лиду в сутки. Без вызова LLM при превышении."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app.db import session
from app.models import RateEvent
from app.settings import get_settings


def count(key: str, window: timedelta) -> int:
    with session() as db:
        return db.scalar(select(func.count()).select_from(RateEvent)
                         .where(RateEvent.key == key, RateEvent.created_at >= datetime.now(UTC) - window)) or 0


def hit(key: str, limit: int, window: timedelta) -> bool:
    """Записать событие и вернуть True, если лимит ещё не превышен."""
    since = datetime.now(UTC) - window
    with session() as db:
        n = db.scalar(select(func.count()).select_from(RateEvent)
                      .where(RateEvent.key == key, RateEvent.created_at >= since))
        if n >= limit:
            return False
        db.add(RateEvent(key=key))
        return True


def allow_message(ip: str | None, lead_id: int | None) -> bool:
    st = get_settings()
    if ip and not hit(f"ip:{ip}", st.rate_limit_per_ip_hour, timedelta(hours=1)):
        return False
    if lead_id is not None and not hit(f"lead:{lead_id}", st.rate_limit_per_lead_day, timedelta(days=1)):
        return False
    return True
