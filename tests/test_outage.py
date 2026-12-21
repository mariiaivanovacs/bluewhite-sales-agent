"""Telegram менеджера недоступен: клиент всё равно получает ответ, записи не отменяются."""

from datetime import UTC, datetime, timedelta

import pytest

from app import agent, crm, identity, integrations, proposals, tools
from app.db import session
from app.llm import LLM
from app.models import Lead, Proposal
from app.settings import get_settings
from channels import email as mail
from tests.fakes import FakeOpenAI, message, server_error, triage

SID = "sess-outage-00000000001"


@pytest.fixture(autouse=True)
def telegram_down(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("telegram is down")
    monkeypatch.setattr(integrations.get("messenger"), "send", boom)
    integrations.get("mailer").calls.clear()
    integrations.get("crm").fail_next = 0
    yield
    integrations.get("crm").fail_next = 0


def say(text="Нужен SEO-аудит", script=None):
    return agent.handle("web", SID, text, llm=LLM(FakeOpenAI(script if script is not None else [
        triage(), message("Расскажите подробнее о сайте?")])))


def lead(**facts):
    with session() as db:
        lid = identity.resolve_lead(db, "web", SID).id
        for k, v in {"company": "Nordpump", "niche": "насосы", **facts}.items():
            identity.set_fact(db, lid, k, str(v))
        identity._link_proven(db, identity._active(db, lid), "email", "anna@nordpump.example", reason="test")
    return lid


def test_model_and_telegram_down():
    r = say(script=[server_error() for _ in range(9)])
    assert r.text and r.handoff


def test_budget_over_and_telegram_down(monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_daily_spend_limit_usd", 0.0)
    assert say().route == "template:paused"


def test_held_lead_and_telegram_down():
    lid = say().lead_id
    with session() as db:
        db.get(Lead, lid).paused_at = datetime.now(UTC)
    assert say("Алло", script=[]).route == "template:on_hold"


def test_handoff_is_recorded():
    lid = lead()
    assert tools.handoff_to_manager(lid, "жалоба", "high")["ok"] and "жалоба" in tools.facts_of(lid)["handoff"]


def test_crm_failure_is_recorded(monkeypatch):
    lid = lead(score=80)
    monkeypatch.setattr(crm, "RETRY_DELAYS", ())
    integrations.get("crm").fail_next = 5
    assert crm.sync_lead(lid)["status"] == "failed" and tools.facts_of(lid)["crm_status"] == "failed"


def test_unverified_letter_is_recorded():
    assert mail.process(mail.fake_letter("a@b.example", "x", "y", authenticated=False)) == "not_authenticated"


def test_proposal_is_not_stuck_when_mail_is_down_too(monkeypatch):
    pid = proposals.draft(lead(), ["seo_audit"])["proposal_id"]

    def boom(*a, **k):
        raise RuntimeError("smtp is down")
    monkeypatch.setattr(integrations.get("mailer"), "send", boom)
    assert proposals.send(pid, "panel")["status"] == "failed"


def test_interrupted_sending_comes_back_for_a_decision():
    pid = proposals.draft(lead(), ["seo_audit"])["proposal_id"]
    now = datetime.now(UTC)
    with session() as db:
        p = db.get(Proposal, pid)
        p.status, p.decided_at = "sending", now - timedelta(minutes=2)
    assert proposals.release_stuck(now) == 0            # ещё может уйти сама
    assert proposals.release_stuck(now + timedelta(minutes=4)) == 1
    with session() as db:
        p = db.get(Proposal, pid)
        assert p.status == "failed" and "check in Demo mailbox" in p.error
    assert proposals.send(pid, "panel")["status"] == "sent"
