"""Слайс 1: склейка каналов только по доказательству, одна лента без потерь."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app import identity as idn
from app.db import session
from app.identity import IdentityError
from app.models import HandoffToken, Lead, VerificationCode


def t(minutes):  # время сообщений задаём явно, чтобы проверять порядок
    return datetime(2026, 12, 20, 10, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def test_same_channel_id_returns_same_lead():
    with session() as db:
        a = idn.resolve_lead(db, "web", "sess-1")
        b = idn.resolve_lead(db, "web", " sess-1 ")
        assert a.id == b.id


def test_email_is_case_insensitive_and_validated():
    with session() as db:
        a = idn.resolve_lead(db, "email", "Alina@Example.com")
        assert idn.resolve_lead(db, "email", "alina@example.com").id == a.id
        with pytest.raises(IdentityError, match="bad_email"):
            idn.resolve_lead(db, "email", "not-an-email")
        with pytest.raises(IdentityError, match="bad_channel"):
            idn.resolve_lead(db, "whatsapp", "1")


def test_handoff_web_to_telegram_links_same_lead():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        tok = idn.issue_handoff(db, lead.id, "telegram")
        got = idn.redeem_handoff(db, tok, "telegram", "555")
        assert got.id == lead.id
        assert idn.find_lead(db, "telegram", "555").id == lead.id


def test_handoff_token_is_single_use():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        tok = idn.issue_handoff(db, lead.id, "telegram")
        idn.redeem_handoff(db, tok, "telegram", "555")
        with pytest.raises(IdentityError, match="token_used"):
            idn.redeem_handoff(db, tok, "telegram", "666")  # чужой человек с тем же токеном
        assert idn.find_lead(db, "telegram", "666") is None


def test_handoff_token_expires():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        tok = idn.issue_handoff(db, lead.id, "telegram")
        db.execute(update(HandoffToken).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        with pytest.raises(IdentityError, match="token_expired"):
            idn.redeem_handoff(db, tok, "telegram", "555")


def test_handoff_token_wrong_channel_and_garbage():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        tok = idn.issue_handoff(db, lead.id, "telegram")
        with pytest.raises(IdentityError, match="token_wrong_channel"):
            idn.redeem_handoff(db, tok, "web", "sess-2")
        with pytest.raises(IdentityError, match="token_invalid"):
            idn.redeem_handoff(db, "made-up", "telegram", "555")
        idn.redeem_handoff(db, tok, "telegram", "555")  # после неудач правильный путь всё ещё работает


def test_handoff_into_existing_telegram_lead_merges_keeping_order():
    with session() as db:
        tg = idn.resolve_lead(db, "telegram", "555")
        idn.add_message(db, tg.id, "telegram", "in", "tg-1", created_at=t(0))
        web = idn.resolve_lead(db, "web", "sess-1")
        idn.add_message(db, web.id, "web", "in", "web-1", created_at=t(5))
        idn.add_message(db, web.id, "web", "out", "web-2", created_at=t(6))
        idn.add_message(db, tg.id, "telegram", "in", "tg-2", created_at=t(10))
        idn.set_fact(db, web.id, "company", "Acme")
        idn.set_fact(db, tg.id, "company", "Old name")
        idn.set_fact(db, tg.id, "budget", "1500")

        tok = idn.issue_handoff(db, web.id, "telegram")
        kept = idn.redeem_handoff(db, tok, "telegram", "555")

        assert kept.id == web.id
        assert [m.text for m in idn.thread(db, web.id)] == ["tg-1", "web-1", "web-2", "tg-2"]
        assert db.get(Lead, tg.id).status == "merged"
        assert idn.thread(db, tg.id)[-1].text == "tg-2"  # старый id ведёт к живому лиду
        assert idn.channels_of(db, web.id) == {"web": ["sess-1"], "telegram": ["555"]}
        from app.models import LeadFact
        facts = {f.key: f.value for f in db.scalars(select(LeadFact).where(LeadFact.lead_id == web.id))}
        assert facts == {"company": "Acme", "budget": "1500"}


def test_email_code_links_and_is_single_use():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        code = idn.request_email_code(db, lead.id, "a@b.lv")
        assert idn.verify_email_code(db, lead.id, code).id == lead.id
        assert idn.find_lead(db, "email", "a@b.lv").id == lead.id
        with pytest.raises(IdentityError, match="code_missing"):
            idn.verify_email_code(db, lead.id, code)


def test_someone_elses_code_does_not_link():
    with session() as db:
        alina = idn.resolve_lead(db, "web", "sess-alina")
        stranger = idn.resolve_lead(db, "web", "sess-stranger")
        code = idn.request_email_code(db, alina.id, "alina@bw.lv")
        with pytest.raises(IdentityError, match="code_missing"):
            idn.verify_email_code(db, stranger.id, code)
        idn.request_email_code(db, stranger.id, "alina@bw.lv")
        with pytest.raises(IdentityError, match="code_wrong"):
            idn.verify_email_code(db, stranger.id, code if code != "000000" else "000001")
        assert idn.find_lead(db, "email", "alina@bw.lv") is None


def test_wrong_code_locks_after_5_attempts():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        code = idn.request_email_code(db, lead.id, "a@b.lv")
        wrong = "111111" if code != "111111" else "222222"
        for _ in range(4):
            with pytest.raises(IdentityError, match="code_wrong"):
                idn.verify_email_code(db, lead.id, wrong)
        with pytest.raises(IdentityError, match="code_locked"):
            idn.verify_email_code(db, lead.id, wrong)
        with pytest.raises(IdentityError, match="code_locked"):
            idn.verify_email_code(db, lead.id, code)  # даже правильный после блокировки


def test_code_expires_and_new_code_cancels_old():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        old = idn.request_email_code(db, lead.id, "a@b.lv")
        new = idn.request_email_code(db, lead.id, "a@b.lv")
        if old != new:
            with pytest.raises(IdentityError):
                idn.verify_email_code(db, lead.id, old)
        db.execute(update(VerificationCode).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        with pytest.raises(IdentityError, match="code_missing"):
            idn.verify_email_code(db, lead.id, new)


def test_code_requests_rate_limited():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        for _ in range(3):
            idn.request_email_code(db, lead.id, "a@b.lv")
        with pytest.raises(IdentityError, match="code_rate_limited"):
            idn.request_email_code(db, lead.id, "a@b.lv")


def test_same_email_without_code_marks_duplicate_not_merge():
    with session() as db:
        owner = idn.resolve_lead(db, "email", "alina@bw.lv")
        idn.add_message(db, owner.id, "email", "in", "private budget 20k")
        other = idn.resolve_lead(db, "web", "sess-x")
        idn.claim_email_unverified(db, other.id, "Alina@bw.lv")
        assert db.get(Lead, other.id).possible_duplicate_of == owner.id
        assert [m.text for m in idn.thread(db, other.id)] == []  # чужая переписка не видна
        assert idn.find_lead(db, "email", "alina@bw.lv").id == owner.id


def test_email_code_for_address_of_other_lead_merges_into_current():
    with session() as db:
        owner = idn.resolve_lead(db, "email", "alina@bw.lv")
        idn.add_message(db, owner.id, "email", "in", "first email", created_at=t(0))
        web = idn.resolve_lead(db, "web", "sess-1")
        idn.claim_email_unverified(db, web.id, "alina@bw.lv")
        idn.add_message(db, web.id, "web", "in", "hi from web", created_at=t(30))
        code = idn.request_email_code(db, web.id, "alina@bw.lv")
        kept = idn.verify_email_code(db, web.id, code)
        assert kept.id == web.id
        assert [m.text for m in idn.thread(db, web.id)] == ["first email", "hi from web"]
        assert db.get(Lead, web.id).possible_duplicate_of is None  # дубль снят после доказательства


def test_merge_cancels_open_tokens_of_dropped_lead():
    with session() as db:
        a = idn.resolve_lead(db, "web", "sess-a")
        b = idn.resolve_lead(db, "telegram", "777")
        tok_b = idn.issue_handoff(db, b.id, "email")
        idn.merge(db, a.id, b.id, reason="test")
        with pytest.raises(IdentityError, match="token_used"):
            idn.redeem_handoff(db, tok_b, "email", "x@y.lv")


def test_reply_channel_is_last_inbound():
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        idn.add_message(db, lead.id, "web", "in", "a", created_at=t(0))
        idn.add_message(db, lead.id, "telegram", "in", "b", created_at=t(1))
        idn.add_message(db, lead.id, "email", "out", "c", created_at=t(2))
        assert idn.reply_channel(db, lead.id) == "telegram"
        assert [m.text for m in idn.thread(db, lead.id, last=2)] == ["b", "c"]


def test_two_parallel_redeems_only_one_wins():
    import threading
    with session() as db:
        lead = idn.resolve_lead(db, "web", "sess-1")
        tok = idn.issue_handoff(db, lead.id, "telegram")
    results, barrier = [], threading.Barrier(2)

    def go(tg_id):
        barrier.wait()
        try:
            with session() as db:
                idn.redeem_handoff(db, tok, "telegram", tg_id)
            results.append("ok")
        except IdentityError as e:
            results.append(e.reason)

    th = [threading.Thread(target=go, args=(x,)) for x in ("555", "666")]
    [x.start() for x in th]
    [x.join() for x in th]
    assert sorted(results) == ["ok", "token_used"]


def test_migration_down_and_up():
    from alembic.config import Config

    from alembic import command
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "0001")
    command.upgrade(cfg, "head")
