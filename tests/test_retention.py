"""Срок хранения: 3 месяца с последнего сообщения, потом лид и все его строки удаляются."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app import identity, retention
from app.db import session
from app.models import ChannelLink, Lead, LeadFact, Message, RateEvent, Trace, VerificationCode

NOW = datetime(2026, 12, 22, 3, 41, tzinfo=UTC)


def lead(ext: str, last_days: float | None, channel: str = "telegram") -> int:
    """Лид с одним сообщением last_days назад (None = без сообщений, создан тогда же, когда и сейчас)."""
    with session() as db:
        lid = identity.resolve_lead(db, channel, ext).id
        db.get(Lead, lid).created_at = NOW - timedelta(days=200)
        if last_days is not None:
            identity.add_message(db, lid, channel, "in", "Здравствуйте, нужен SEO-аудит",
                                 created_at=NOW - timedelta(days=last_days))
            identity.set_fact(db, lid, "niche", "стоматология")
            db.add(VerificationCode(lead_id=lid, email="a@b.example", code_hash="x$y", expires_at=NOW))
            db.add(Trace(lead_id=lid, kind="route", name="turn"))
            db.add(RateEvent(key=f"lead:{lid}", created_at=NOW - timedelta(days=last_days)))
    return lid


def ids() -> set[int]:
    with session() as db:
        return set(db.scalars(select(Lead.id)))


def test_removes_silent_leads_with_every_row_and_keeps_recent_ones():
    old, fresh, edge = lead("1", 120), lead("2", 10), lead("3", 89)
    assert retention.run(NOW) == 1
    assert ids() == {fresh, edge}
    with session() as db:
        for t in (Message, LeadFact, VerificationCode, ChannelLink, Trace):
            assert not db.scalar(select(func.count()).select_from(t).where(t.lead_id == old)), t.__name__
        assert not db.scalar(select(func.count()).select_from(RateEvent).where(RateEvent.key == f"lead:{old}"))


def test_lead_without_messages_counts_from_creation():
    quiet = lead("4", None)
    assert retention.run(NOW) == 1 and quiet not in ids()


def test_merged_leads_live_and_die_together():
    web, tg = lead("web-1", 150, "web"), lead("5", 5)
    with session() as db:
        db.get(Lead, web).merged_into, db.get(Lead, web).status = tg, "merged"
    assert retention.run(NOW) == 0            # человек писал 5 дней назад в Telegram: старая переписка с сайта остаётся
    with session() as db:
        db.execute(Message.__table__.update().where(Message.lead_id == tg).values(created_at=NOW - timedelta(days=100)))
    assert retention.run(NOW) == 2 and not ids() & {web, tg}


def test_future_call_keeps_the_lead():
    lid = lead("6", 120)
    with session() as db:
        identity.set_fact(db, lid, "meeting_at", (NOW + timedelta(days=3)).isoformat())
    assert retention.run(NOW) == 0 and lid in ids()


def test_duplicate_mark_on_a_kept_lead_is_cleared():
    gone, kept = lead("7", 120), lead("8", 1)
    with session() as db:
        db.get(Lead, kept).possible_duplicate_of = gone
    assert retention.run(NOW) == 1
    with session() as db:
        assert db.get(Lead, kept).possible_duplicate_of is None


def test_zero_days_switches_it_off(monkeypatch):
    from app.settings import get_settings
    lead("9", 400)
    monkeypatch.setattr(get_settings(), "retention_days", 0)
    assert retention.run(NOW) == 0
