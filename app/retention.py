"""Срок хранения данных лида: 3 месяца с последнего сообщения (решение владельца, 22.12.2026).

Удаляем всё, что связано с лидом: переписку, факты, письма, коды, ссылки перехода, предложения, трассу
и счётчики лимитов. Склеенные лиды считаются одним человеком: срок идёт от последнего сообщения
любого из них, и удаляются они вместе. Лида с будущим звонком не трогаем.
Копия в HubSpot живёт по правилам HubSpot: эта уборка её не трогает.
"""

from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update

from app.db import session
from app.models import (
    ChannelLink,
    EmailMessage,
    HandoffToken,
    Lead,
    LeadFact,
    Message,
    Proposal,
    RateEvent,
    Trace,
    VerificationCode,
)
from app.settings import get_settings
from app.trace import span

LEAD_TABLES = (Proposal, EmailMessage, HandoffToken, VerificationCode, LeadFact, Message, ChannelLink, Trace)


def remove(db, ids: list[int]) -> None:
    """Удалить лидов и все их строки. ids должны включать склеенных в них лидов."""
    if not ids:
        return
    for t in LEAD_TABLES:
        db.execute(delete(t).where(t.lead_id.in_(ids)))
    db.execute(delete(RateEvent).where(RateEvent.key.in_([f"lead:{i}" for i in ids])))
    db.execute(update(Lead).where(Lead.possible_duplicate_of.in_(ids)).values(possible_duplicate_of=None))
    db.execute(update(Lead).where(Lead.merged_into.in_(ids), Lead.id.not_in(ids)).values(merged_into=None))
    db.execute(update(Lead).where(Lead.id.in_(ids)).values(merged_into=None, possible_duplicate_of=None))
    db.execute(delete(Lead).where(Lead.id.in_(ids)))


def _root(parent: dict[int, int | None], i: int) -> int:
    seen = set()
    while parent.get(i) and i not in seen:
        seen.add(i)
        i = parent[i]
    return i


def expired(db, now: datetime, days: int) -> list[int]:
    """Лиды, у которых вся группа склеенных молчит дольше срока и нет будущего звонка."""
    parent = dict(db.execute(select(Lead.id, Lead.merged_into)).all())
    last = dict(db.execute(select(Message.lead_id, func.max(Message.created_at)).group_by(Message.lead_id)).all())
    born = dict(db.execute(select(Lead.id, Lead.created_at)).all())
    meeting = {lid for lid, at in db.execute(select(LeadFact.lead_id, LeadFact.value)
                                             .where(LeadFact.key == "meeting_at")).all()
               if at and datetime.fromisoformat(at) > now}
    groups: dict[int, list[int]] = {}
    for i in parent:
        groups.setdefault(_root(parent, i), []).append(i)
    cut, out = now - timedelta(days=days), []
    for members in groups.values():
        newest = max(last.get(i) or born[i] for i in members)
        if newest < cut and not meeting.intersection(members):
            out.extend(members)
    return sorted(out)


def run(now: datetime) -> int:
    days = get_settings().retention_days
    if days <= 0:          # 0 = не удалять (локальная разработка)
        return 0
    with session() as db:
        ids = expired(db, now, days)
        remove(db, ids)
    with span("job", "retention", removed=len(ids), days=days):
        return len(ids)

