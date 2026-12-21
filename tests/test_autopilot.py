"""Слайс 11: напоминания, утренний дайджест, вопросы без ответа, демо-лиды, лента."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import activity, agent, autopilot, control, identity, integrations, tools
from app.db import session
from app.llm import LLM
from app.main import app
from app.models import Lead, Message, Proposal, Trace, UsageLedger
from app.settings import get_settings
from app.trace import request_id, span
from jobs import digest, followups, kb_gaps, simulator
from jobs.__main__ import minute
from tests.fakes import FakeOpenAI, message, triage

NOON = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)   # среда, 12:00 в Риге
H = timedelta(hours=1)
GOOD = {"company": "Nord", "niche": "pumps", "market": "Germany", "budget_eur_month": 2000, "is_b2b": True,
        "role": "owner"}


@pytest.fixture(autouse=True)
def _mocks():
    for n in ("messenger", "mailer", "calendar", "crm"):
        integrations.get(n).calls.clear()


@pytest.fixture
def c():
    return TestClient(app, headers={"X-BW-Panel": "1"})


def talk(ago=25 * H, now=NOON, channel="email", ext="anna@nord.example", facts=GOOD, last="Чем поможете?",
         route="agent", demo=None):
    with session() as db:
        lead = identity.resolve_lead(db, channel, ext)
        lead.demo, lid = demo, lead.id
        identity.add_message(db, lid, channel, "in", last, created_at=now - ago)
        if route:
            identity.add_message(db, lid, channel, "out", "Ответ", meta={"route": route}, created_at=now - ago + timedelta(seconds=5))
    if facts:
        tools.lead_upsert_facts(lid, facts)
    return lid


def why(lid, now=NOON):
    with session() as db:
        return followups.check(db, db.get(Lead, lid), now)


def fact(lid, k, v):
    with session() as db:
        identity.set_fact(db, lid, k, v)


def reminders(lid):
    with session() as db:
        return [m.text for m in identity.thread(db, lid) if (m.meta or {}).get("route") == "followup"]


def llm(text="Здравствуйте! Вы искали клиентов в Германии. Вопрос ещё актуален?"):
    return LLM(FakeOpenAI([message(text)]))


# ---------------------------------------------------------------- напоминания

def test_first_after_24h_second_after_72h_then_silence():
    lid = talk(ago=25 * H)
    assert followups.run(NOON, llm()) == 1
    assert "Германии" in reminders(lid)[0] and tools.facts_of(lid)["stage"] == "follow_up"
    assert [k["to"] for op, k in integrations.get("mailer").calls] == ["anna@nord.example"]
    with session() as db:   # часы сообщений в тесте свои
        db.scalars(select(Message).where(Message.direction == "out").order_by(Message.id.desc())).first().created_at = NOON
    assert followups.run(NOON + 2 * H, llm()) == 0                    # второе ещё рано
    assert followups.run(NOON + 48 * H, llm("Последнее напоминание, пишите в любое время.")) == 1
    assert why(lid, NOON + 80 * H).why == "two reminders sent, silent"


def test_too_early_and_too_old():
    assert why(talk(ago=23 * H)).at > NOON
    assert why(talk(ago=8 * 24 * H, ext="old@nord.example")).why == "silent for more than a week"


def test_never_at_night():
    night = NOON.replace(hour=21)                                      # 23:00 в Риге
    lid = talk(ago=25 * H, now=night)
    assert why(lid, night).at == datetime(2026, 12, 17, 6, 0, tzinfo=UTC)  # 08:00 утра
    assert followups.run(night, llm()) == 0 and followups.run(night + 9 * H, llm()) == 1


def test_night_is_counted_in_the_lead_timezone():
    lid = talk()
    fact(lid, "timezone", "America/New_York")                          # у лида 5 утра
    assert why(lid).at == datetime(2026, 12, 16, 13, 0, tzinfo=UTC)


@pytest.mark.parametrize("kw,facts,expected", [
    ({"route": None}, {}, "we owe an answer"),
    ({"route": "template:error"}, {}, "we owe an answer"),
    ({"route": "manager"}, {}, "a manager leads this conversation"),
    ({"route": "template:vendor_spam"}, {}, "not a client"),
    ({"last": "Не пишите мне больше"}, {}, "asked not to be contacted"),
    ({"last": "please stop messaging me"}, {}, "asked not to be contacted"),
    ({"facts": None}, {}, "too little is known"),
    ({}, {"handoff": "high: x"}, "handed to a manager"),
    ({}, {"meeting_at": "2026-12-10T10:00:00+00:00"}, "a call is booked"),
    ({}, {"last_signal": "not_ready"}, "they said not now"),
    ({}, {"score": "10", "wants_free_work": "true"}, "low score"),
    ({}, {"score": "10", "is_b2b": "false"}, "low score"),
    ({"channel": "web", "ext": "web-session-auto-000001"}, {},
     "only the web chat is known, no email or Telegram"),
])
def test_who_is_never_reminded(kw, facts, expected):
    lid = talk(**kw)
    for k, v in facts.items():
        fact(lid, k, v)
    assert why(lid).why == expected
    assert followups.run(NOON, llm()) == 0 and not reminders(lid)


def test_stop_word_inside_a_normal_sentence_does_not_count():
    assert why(talk(last="We want to stop wasting money on ads")).n == 1


def test_paused_lead_pending_proposal_and_global_pause():
    lid = talk()
    with session() as db:
        db.add(Proposal(lead_id=lid, subject="s", body="b"))
    assert why(lid).why == "the proposal waits for a manager"
    with session() as db:
        db.scalar(select(Proposal)).status = "sent"
    control.put(control.PAUSE, "1")
    assert followups.run(NOON, llm()) == 0
    control.put(control.PAUSE, "0")
    with session() as db:
        db.get(Lead, lid).paused_at = NOON
    assert why(lid).why == "a manager leads this conversation"


def test_web_lead_with_known_email_gets_an_email():
    lid = talk(channel="web", ext="web-session-auto-000002")
    with session() as db:
        identity._link_proven(db, db.get(Lead, lid), "email", "w@nord.example", "test")
    assert why(lid).channel == "email"


def test_lead_who_replied_while_we_were_writing_gets_nothing(monkeypatch):
    lid = talk()

    def slow(*a, **k):
        with session() as db:
            identity.add_message(db, lid, "email", "in", "Я тут!", created_at=NOON)
        return "Напоминание", "model"
    monkeypatch.setattr(followups, "compose", slow)
    assert followups.run(NOON) == 0 and not reminders(lid) and not integrations.get("mailer").calls


@pytest.mark.parametrize("bad", ["Сделаем за 777 €, вопрос актуален?", "Гарантируем 20 встреч в месяц!", "", "Hello, still interested in our help with your market?"])
def test_bad_model_text_is_replaced_by_the_template(bad):
    lid = talk()
    assert followups.run(NOON, llm(bad)) == 1
    assert reminders(lid) == [followups.TEXT[("ru", 1)]]


def test_model_down_or_budget_used_still_sends_the_template():
    lid = talk()
    with session() as db:
        db.add(UsageLedger(day=datetime.now(UTC).date(), model="x", cost_usd=99))
    assert followups.run(NOON, llm()) == 1 and reminders(lid) == [followups.TEXT[("ru", 1)]]


def test_failed_delivery_leaves_no_false_message_and_is_not_repeated(monkeypatch):
    lid = talk()
    monkeypatch.setattr("channels.email.send_to_lead", lambda *a, **k: None)
    assert followups.run(NOON, llm()) == 0 and not reminders(lid)
    assert why(lid).why == "the reminder was not delivered"


def test_reply_after_a_reminder_starts_the_count_again():
    lid = talk()
    followups.run(NOON, llm())
    with session() as db:   # часы сообщений в тесте свои
        db.scalars(select(Message).order_by(Message.id.desc())).first().created_at = NOON
    talk(ago=-H)
    assert why(lid, NOON + 26 * H).n == 1


def test_switches_are_off_by_default():
    lid = talk(now=datetime.now(UTC))
    minute(datetime.now(UTC))
    assert not reminders(lid) and not integrations.get("messenger").calls and autopilot.alive()


# ---------------------------------------------------------------- дайджест

def test_digest_once_a_day_in_the_morning_only():
    talk(ago=2 * H)
    talk(ago=2 * H, ext="demo@x.example", demo="vendor", facts=None)
    assert not digest.run(NOON.replace(hour=5)) and not digest.run(NOON.replace(hour=11))   # 7:00 и 13:00
    assert digest.run(NOON.replace(hour=7)) and not digest.run(NOON.replace(hour=7, minute=30))
    (_, k), = integrations.get("messenger").calls
    assert "Писали: 1" in k["text"] and "Демо-лидов обработано: 1" in k["text"]


def test_empty_digest_is_not_sent():
    assert not digest.run(NOON.replace(hour=7)) and not integrations.get("messenger").calls


# ---------------------------------------------------------------- вопросы без ответа

def ask(q, hits, rid, lid):
    tok = request_id.set(rid)
    with session() as db:
        identity.add_message(db, lid, "email", "in", "Работаете с Японией?", meta={"request_id": rid})
    for h in hits:
        with span("kb", "search", query=q) as s:
            s.data["hits"] = h
    request_id.reset(tok)


class Embedder:
    def embed(self, texts):
        return [[0.1] * 1536 for _ in texts]


def test_gaps_answer_and_dismiss(c, monkeypatch):
    lid = talk()
    ask("japan market", [0, 0], "r1", lid)
    ask("Japan market?", [0], "r2", lid)
    ask("prices", [0, 3], "r3", lid)           # со второй попытки нашлось
    ask("warranty", [0], "r4", lid)
    gaps = c.get("/api/admin/kb/gaps").json()["gaps"]
    assert [(g["topic"], g["times"]) for g in gaps] == [("japan market", 2), ("warranty", 1)]
    monkeypatch.setattr("app.kb_docs.get_embedder", Embedder)
    text = "No, we work with Europe, the UK and the USA. We do not run campaigns in Japan at the moment."
    assert c.post(f"/api/admin/kb/gaps/{gaps[0]['key']}/answer", json={"answer": text}).status_code == 200
    assert c.post(f"/api/admin/kb/gaps/{gaps[1]['key']}/dismiss").status_code == 200
    assert kb_gaps.find(datetime.now(UTC)) == [] and len(c.get("/api/admin/kb").json()["documents"]) == 1
    assert c.post(f"/api/admin/kb/gaps/{gaps[1]['key']}/dismiss").status_code == 404


# ---------------------------------------------------------------- демо-лиды

def test_demo_lead_never_reaches_real_systems(monkeypatch):
    demo, real = talk(demo="vendor", ext="d@x.example"), talk()
    st = get_settings()
    for k, v in {"crm_mode": "n8n", "calendar_mode": "n8n", "mail_mode": "gmail", "messenger_mode": "telegram",
                 "telegram_bot_token": "x", "manager_chat_id": "1"}.items():
        monkeypatch.setattr(st, k, v)
    monkeypatch.setattr(integrations, "_live", dict.fromkeys(("crm", "calendar", "mailer", "messenger"), "LIVE"))
    for n in ("crm", "calendar", "mailer", "messenger"):
        assert type(integrations.get(n, demo)).__name__.startswith("Mock")
        assert integrations.get(n, real) == "LIVE"


def test_simulator_writes_only_as_its_own_lead():
    real = talk()
    with pytest.raises(ValueError):
        simulator.step(real, NOON)


def test_demo_conversation_runs_to_the_end_by_itself():
    control.put("sim_last", "geo_marketer")               # следующий по кругу: vendor, одна реплика
    now = datetime.now(UTC)
    lid = simulator.start(now)
    with pytest.raises(simulator.DemoDenied):
        simulator.start(now)                              # по одному за раз
    fake = LLM(FakeOpenAI([triage("en", "vendor_spam"), message("x")]))
    simulator.run(now, fake)
    assert simulator.running(now) == []
    with session() as db:
        assert db.scalar(select(func.count()).select_from(Message).where(Message.lead_id == lid)) == 3  # с приветствием


def test_email_scenario_goes_through_the_mailbox(monkeypatch):
    monkeypatch.setattr(agent, "handle", lambda ch, ext, text, llm=None: agent.Reply("Ответ", simulator.running(datetime.now(UTC))[0]))
    lid = simulator.start(datetime.now(UTC))
    simulator.step(lid, datetime.now(UTC))
    (_, k), = integrations.get("mailer").calls
    assert k["to"].endswith("@baltpress.example")


def test_schedule_fires_once_and_skips_missed_hours():
    autopilot.switch("demo", True)
    at = datetime(2030, 1, 9, 23, 5, tzinfo=UTC)          # 01:05 в Риге, слот 01:00
    count = lambda: len(simulator.running(at))
    simulator.run(at)
    assert count() == 1
    with session() as db:
        db.query(Lead).update({"paused_at": at})
    simulator.run(at + timedelta(minutes=5))
    assert count() == 0
    simulator.run(at + timedelta(hours=2, minutes=20))    # 03:25: до 03:30 ничего
    assert count() == 0
    simulator.run(at + timedelta(hours=4))                # 03:30 проспали больше 45 минут
    with session() as db:
        assert db.scalar(select(func.count()).select_from(Lead)) == 1


def test_demo_keeps_half_of_the_budget_for_people():
    with session() as db:
        db.add(UsageLedger(day=datetime.now(UTC).date(), model="x", cost_usd=get_settings().llm_daily_spend_limit_usd / 2))
    with pytest.raises(simulator.DemoDenied):
        simulator.start(datetime.now(UTC))


def test_clean_removes_only_old_demo_leads():
    old, fresh, real = talk(demo="vendor", ext="o@x.example"), talk(demo="vendor", ext="f@x.example"), talk()
    with session() as db:
        for i in (old, real):
            db.get(Lead, i).created_at = NOON - timedelta(days=30)
        db.get(Lead, fresh).created_at = NOON
    assert simulator.clean(NOON) == 1
    with session() as db:
        assert set(db.scalars(select(Lead.id))) == {fresh, real}


# ---------------------------------------------------------------- панель

def test_feed_shows_steps_and_human_help(c):
    lid = talk(now=datetime.now(UTC), ago=H)
    with span("agent", "turn", lead_id=lid, channel="email", route="agent"):
        pass
    x, = activity.feed(datetime.now(UTC))["leads"]
    assert x["alone"] and x["steps"][0]["text"].startswith(("New lead in email", "Scored"))
    c.put(f"/api/admin/leads/{lid}/facts", json={"facts": {"company": "Nord 2"}})
    assert not c.get("/api/admin/autopilot").json()["feed"]["leads"][0]["alone"]


def test_proposal_approved_by_a_person_is_not_called_autonomous():
    lid, at = talk(now=datetime.now(UTC), ago=H), datetime.now(UTC)
    with span("agent", "turn", lead_id=lid, channel="email", route="agent"):
        pass
    with session() as db:
        db.add(Proposal(lead_id=lid, subject="s", body="b", status="sent", decided_by="telegram", decided_at=at))
    x, = activity.feed(datetime.now(UTC))["leads"]
    assert not x["alone"] and "Proposal sent after a manager approved it" in [s["text"] for s in x["steps"]]


def test_only_admin_switches_and_guest_sees_nothing(c):
    assert c.put("/api/admin/autopilot", json={"name": "demo", "on": True}).json()["on"]["demo"]
    assert c.put("/api/admin/autopilot", json={"name": "other", "on": True}).status_code == 422
    assert c.post("/api/admin/autopilot/demo").status_code == 503       # процесс не запущен
    c.post("/api/admin/login", json={"password": "", "role": "manager"})
    assert c.get("/api/admin/autopilot").status_code == 200
    assert c.put("/api/admin/autopilot", json={"name": "demo", "on": False}).status_code == 403
    c.post("/api/admin/login", json={"password": "", "role": "guest"})
    assert c.get("/api/admin/autopilot").status_code in (401, 403)
    with session() as db:
        assert db.scalar(select(func.count()).select_from(Trace).where(Trace.name == "autopilot")) == 1
