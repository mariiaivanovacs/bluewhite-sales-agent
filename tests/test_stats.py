"""Статистика вверху вкладки Autopilot: кого и что считаем, когда молчим, что требует внимания."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import identity, stats
from app.db import session
from app.main import app
from app.models import EmailMessage, Lead, LeadFact, Message, Proposal, Trace, UsageLedger
from app.settings import get_settings


@pytest.fixture
def c():
    return TestClient(app, headers={"X-BW-Panel": "1"})


def put(*rows):
    with session() as db:
        db.add_all(rows)


def lead(ago=0, demo=None, **facts):
    with session() as db:
        x = Lead(created_at=datetime.now(UTC) - timedelta(days=ago), demo=demo)
        db.add(x)
        db.flush()
        for k, v in facts.items():
            db.add(LeadFact(lead_id=x.id, key=k, value=str(v)))
        return x.id


def turn(lid, ms=5000, route="agent", channel="web"):
    return Trace(lead_id=lid, kind="agent", name="turn", channel=channel, latency_ms=ms, data={"route": route})


def spend(lid, usd):
    return Trace(lead_id=lid, kind="llm", name="reply", cost_usd=usd)


def get(days=7):
    return stats.stats(datetime.now(UTC), days)


def titles(d):
    return [x["title"] for x in d["attention"]]


def test_empty_panel_says_everything_works():
    d = get()
    assert d["leads"] == d["booked"] == 0 and d["attention"] == [] and d["per_lead_usd"] is d["median_s"] is None
    assert len(d["by_day"]) == 7 and len(get(30)["by_day"]) == 30
    assert d["by_day"][-1]["day"] == datetime.now(UTC).date().isoformat()


def test_few_leads_hide_price_speed_and_forecast():
    for _ in range(stats.ENOUGH - 1):
        lid = lead()
        put(spend(lid, 0.05), turn(lid))
    d = get()
    assert d["leads"] == 19 and d["per_lead_usd"] is d["leads_a_day"] is d["median_s"] is d["p95_s"] is None
    lead()
    d = get()
    assert d["per_lead_usd"] == pytest.approx(0.95 / 20, abs=1e-4) and d["median_s"] == 5
    assert d["leads_a_day"] == int(d["limit_usd"] / (0.95 / 20))


def test_demo_leads_count_only_in_daily_spend():
    for _ in range(20):
        put(spend(lead(), 0.05))
    demo = lead(demo="manufacturer", score=90, meeting_at="2026-12-23T13:00:00+02:00", handoff="x", crm_status="failed")
    put(spend(demo, 5.0), turn(demo, 60_000), UsageLedger(day=datetime.now(UTC).date(), model="m", cost_usd=6.0),
        Trace(lead_id=demo, kind="guard", name="output", status="blocked", request_id="r"),
        Trace(lead_id=demo, kind="integration", name="calendar_book", status="error"))
    d = get()
    assert (d["leads"], d["qualified"], d["booked"], d["manager"], d["corrected"]) == (20, 0, 0, 0, 0)
    assert d["per_lead_usd"] == pytest.approx(0.05) and d["by_day"][-1]["usd"] == d["spent_usd"] == 6.0
    assert titles(d) == ["Daily AI limit reached"]


def test_funnel_uses_leads_of_the_period_and_the_crm_rule():
    lead(score=39)
    lead(score=40)
    booked = lead(score=60, meeting_at="2026-12-23T13:00:00+02:00")
    lead(score=60, meeting_at="", meeting_cancelled="2026-12-23T13:00:00+02:00")
    lead(score=95, lead_type="vendor_spam")
    lead(handoff="wants a person")
    old = lead(ago=10, score=80, meeting_at="2026-12-23T13:00:00+02:00")
    put(*(Proposal(lead_id=i, status=s, subject="s", body="b") for i, s in
          ((booked, "replaced"), (booked, "sent"), (booked, "sent"), (old, "sent"))),
        *(Trace(lead_id=booked, kind="guard", name="output", status="blocked", request_id="one") for _ in range(2)),
        Trace(lead_id=booked, kind="guard", name="input", status="blocked", request_id="two"))
    d = get()
    assert (d["leads"], d["qualified"], d["booked"], d["proposals"], d["manager"], d["corrected"]) == (6, 4, 1, 1, 1, 1)
    d = get(30)
    assert (d["leads"], d["booked"], d["proposals"]) == (7, 2, 2)


def test_merged_lead_is_one_lead_with_the_whole_cost():
    keep, gone = lead(), lead()
    with session() as db:
        x = db.get(Lead, gone)
        x.status, x.merged_into = "merged", keep
    for _ in range(19):
        lead()
    put(spend(keep, 1.0), spend(gone, 1.0))
    d = get()
    assert d["leads"] == 20 and d["per_lead_usd"] == pytest.approx(0.1)


def test_only_unfixed_failures_need_attention():
    asks_email, fixed, broken = lead(), lead(meeting_at="2026-12-23T13:00:00+02:00"), lead(company="Nordwood")
    put(Trace(lead_id=asks_email, kind="tool", name="calendar_book", status="error", data={"denied": "need_verified_email"}),
        Trace(lead_id=fixed, kind="integration", name="calendar_book", status="error"),
        Trace(lead_id=broken, kind="integration", name="calendar_book", status="error"))
    lead(crm_status="ok")
    lead(crm_status="failed")
    now = datetime.now(UTC)
    for lid, last in ((lead(), "sent"), (lead(), "failed")):
        for n, st in enumerate(("failed", last)):
            put(EmailMessage(message_id=f"<{lid}-{n}>", lead_id=lid, direction="out", address="a@b.example", subject="s", body="b",
                             status=st, created_at=now - timedelta(minutes=5 - n)))
    d = get()
    assert sorted(titles(d)) == ["Call was not booked", "Deal is not saved in the CRM", "Email was not delivered"]
    assert next(x for x in d["attention"] if x["title"].startswith("Call"))["who"] == "Nordwood"


def test_lead_without_an_answer_stays_until_somebody_answers():
    lid = lead()
    with session() as db:
        identity.add_message(db, lid, "web", "in", "сколько стоит?")
        identity.add_message(db, lid, "web", "out", "Демо на паузе", meta={"route": "template:paused"})
    d = get()
    assert titles(d) == ["No answer from the agent"] and d["attention"][0]["lead_id"] == lid
    with session() as db:
        identity.add_message(db, lid, "web", "out", "Отвечаю", meta={"route": "manager"}, created_at=datetime.now(UTC) + timedelta(seconds=1))
        assert db.query(Message).count() == 3
    assert titles(get()) == []


def test_slow_answers_are_grouped_by_channel():
    a, b = lead(), lead()
    put(turn(a, 21_000, channel="telegram"), turn(b, 25_000, channel="telegram"), turn(a, 19_000), turn(a, 90_000, route="template:error"))
    d = get()
    assert titles(d) == ["Slow answers in Telegram"] and d["attention"][0]["lead_id"] == b
    assert d["attention"][0]["text"].startswith("2 answers")


def test_day_is_the_same_as_in_the_daily_limit(monkeypatch):
    now = datetime(2026, 12, 21, 23, 30, tzinfo=UTC)     # в Риге уже 22-е, лимит ещё за 21-е
    put(UsageLedger(day=now.date(), model="m", cost_usd=1.0))
    d = stats.stats(now)
    assert d["by_day"][-1] == {"day": "2026-12-21", "usd": 1.0, "leads": 0} and d["resets_at"].startswith("2026-12-22T00:00")
    monkeypatch.setattr(get_settings(), "llm_daily_spend_limit_usd", 0.0)
    assert "Daily AI limit reached" in titles(get())


def test_endpoint_is_for_staff_and_two_periods(c, monkeypatch):
    assert c.get("/api/admin/stats?days=30").json()["days"] == 30
    assert c.get("/api/admin/stats?days=5").status_code == 422
    monkeypatch.setattr(get_settings(), "admin_password", "x" * 12)
    assert c.get("/api/admin/stats").status_code in (401, 403)
