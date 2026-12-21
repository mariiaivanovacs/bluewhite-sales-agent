"""Повторы, обрывы и одновременные запросы: ничего не теряется и не двоится (docs/live.md, docs/calendar.md 25)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import agent, identity, integrations, meetings, outbound, tools
from app.db import session
from app.llm import LLM
from app.main import app
from app.models import Lead, Message
from tests.fakes import FakeOpenAI, message, triage

SID, KEY = "web-session-reliab-0001", "key-0000001"


@pytest.fixture(autouse=True)
def _mocks():
    cal = integrations.get("calendar")
    cal.bookings.clear()
    cal.taken.clear()
    cal.fail_next = cal.lose_answer = 0
    for n in ("mailer", "messenger", "calendar"):
        integrations.get(n).calls.clear()
    yield cal
    cal.fail_next = cal.lose_answer = 0


def say(text, key=None, ext=SID, reply="Понятно, расскажите подробнее.", script=None):
    fake = FakeOpenAI([triage(), message(reply)] if script is None else script)
    return agent.handle("web", ext, text, llm=LLM(fake), key=key), fake


def rows(ext=SID):
    with session() as db:
        lead = identity.find_lead(db, "web", ext)
        return identity.thread(db, lead.id)


# ---------------------------------------------------------------- сообщения клиента

def test_simultaneous_first_messages_are_all_saved():
    for n in range(5):
        ext = f"web-session-race-{n:06d}"
        with ThreadPoolExecutor(4) as pool:
            out = list(pool.map(lambda i, e=ext: say(f"сообщение {i}", ext=e)[0], range(4)))
        msgs = rows(ext)
        assert {m.text for m in msgs if m.direction == "in"} == {f"сообщение {i}" for i in range(4)}
        assert sum((m.meta or {}).get("route") == "template:greeting" for m in msgs) == 1
        assert msgs[0].direction == "out" and len({r.lead_id for r in out}) == 1
    with session() as db:
        assert db.scalar(select(func.count()).select_from(Lead)) == 5


def while_thinking(monkeypatch, later, **reply):
    """Клиент пишет второе сообщение, пока агент думает над первым."""
    real, once = agent._decide, []

    def decide(*a, **k):
        r = real(*a, **k)
        if not once:
            once.append(1)
            say(later, "key-0000005", reply="Ответ на оба. Какой бюджет?")
            for k_, v in reply.items():
                setattr(r, k_, v)
        return r
    monkeypatch.setattr(agent, "_decide", decide)
    r, _ = say("Делаем насосы", KEY)
    return r, [m.text for m in rows() if m.direction == "out"][1:]


def test_two_quick_messages_get_one_answer(monkeypatch):
    r, outs_ = while_thinking(monkeypatch, "и ещё: рынок Швеция")
    assert r.text == "" and outs_ == ["Ответ на оба. Какой бюджет?"]


def test_answer_stays_when_something_was_done(monkeypatch):
    r, outs_ = while_thinking(monkeypatch, "и ещё: рынок Швеция", acted=True)
    assert r.text and len(outs_) == 2


def test_answer_stays_when_the_later_message_is_only_a_code(monkeypatch):
    r, _ = while_thinking(monkeypatch, "123456")
    assert r.text


def test_repeat_returns_the_same_answer_without_the_model():
    first, _ = say("Делаем насосы", KEY)
    again, fake = say("Делаем насосы", KEY, script=[])
    assert again.text == first.text and not fake.calls and set(again.message_ids) == set(first.message_ids)
    assert [m.direction for m in rows()] == ["out", "in", "out"]


def test_same_text_with_a_new_key_is_a_new_message():
    say("Да", KEY)
    say("Да", "key-0000002")
    assert sum(m.direction == "in" for m in rows()) == 2


def test_repeat_while_answering_waits_and_after_a_crash_answers():
    def crash(*_a, **_k):
        raise RuntimeError("process died")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(agent, "_decide", crash)
        with pytest.raises(RuntimeError):
            say("Делаем насосы", KEY)
    waiting, fake = say("Делаем насосы", KEY, script=[])
    assert waiting.text == "" and waiting.route == "repeat" and not fake.calls
    with session() as db:
        for m in db.scalars(select(Message)):
            m.created_at -= timedelta(minutes=3)
    r, _ = say("Делаем насосы", KEY)
    assert r.text and [m.direction for m in rows()] == ["out", "in", "out"]
    assert say("Делаем насосы", KEY, script=[])[0].text == r.text     # и этот ответ тоже не двоится


def test_other_visitor_cannot_read_an_answer_by_key():
    say("Секрет", KEY, reply="Ответ первому. Что ещё важно?")
    r, _ = say("Привет", KEY, ext="web-session-reliab-0002", reply="Ответ второму. Что ещё важно?")
    assert "второму" in r.text


def test_header_knows_who_leads():
    c = TestClient(app, headers={"X-BW-Panel": "1"})
    lid = say("Делаем насосы", KEY)[0].lead_id

    def hist():
        return c.post("/api/history", json={"session_id": SID}).json()
    assert hist()["human"] is False and next(m for m in hist()["messages"] if m["direction"] == "in")["key"] == KEY
    c.put(f"/api/admin/leads/{lid}/pause", json={"paused": True})
    assert hist()["human"] is True
    assert c.post("/api/chat", json={"session_id": SID, "text": "Ау"}).json()["human"] is True
    assert c.post("/api/chat", json={"session_id": SID, "text": "Ау", "key": "bad key!"}).status_code == 422


# ---------------------------------------------------------------- ответ менеджера

def tg_lead():
    return agent.handle("telegram", "777", "Привет", llm=LLM(FakeOpenAI([triage(), message("Да. Чем помочь?")]))).lead_id


def outs(lid):
    with session() as db:
        return [m for m in identity.thread(db, lid) if (m.meta or {}).get("route") == "manager"]


def test_manager_reply_repeated_is_sent_once(monkeypatch):
    lid, sent = tg_lead(), []
    monkeypatch.setattr(outbound, "deliver", lambda *a: sent.append(a[3]))
    c = TestClient(app, headers={"X-BW-Panel": "1"})
    body = {"text": "Пишет Анна.", "key": KEY}
    assert [c.post(f"/api/admin/leads/{lid}/reply", json=body).status_code for _ in range(3)] == [200] * 3
    assert sent == ["Пишет Анна."] and len(outs(lid)) == 1
    c.post(f"/api/admin/leads/{lid}/reply", json=body | {"key": "key-0000009"})     # тот же текст намеренно
    assert len(sent) == 2


def test_manager_double_click_from_two_tabs_is_sent_once(monkeypatch):
    import time
    lid, sent = tg_lead(), []

    def slow(*a):
        time.sleep(0.4)
        sent.append(a[3])
    monkeypatch.setattr(outbound, "deliver", slow)
    c = TestClient(app, headers={"X-BW-Panel": "1"})
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(lambda _: c.post(f"/api/admin/leads/{lid}/reply",
                                                 json={"text": "Да", "key": KEY}).status_code, range(2)))
    assert codes == [200, 409] and len(sent) == 1 and len(outs(lid)) == 1


@pytest.mark.parametrize(("err", "code", "kept"), [(httpx.ReadTimeout("x"), 424, 1), (httpx.ConnectError("x"), 502, 0),
                                                   (RuntimeError("telegram said no"), 502, 0)])
def test_telegram_break_during_sending(monkeypatch, err, code, kept):
    from app.settings import get_settings
    from channels import telegram
    lid = tg_lead()
    monkeypatch.setattr(get_settings(), "telegram_bot_token", "test")

    def boom(*_a, **_k):
        raise err
    monkeypatch.setattr(telegram.Bot, "send", boom)
    c = TestClient(app, headers={"X-BW-Panel": "1"})
    body = {"text": "Пишет Анна.", "key": KEY}
    assert c.post(f"/api/admin/leads/{lid}/reply", json=body).status_code == code
    d = c.get(f"/api/admin/leads/{lid}").json()
    assert len(outs(lid)) == kept and d["paused"] is bool(kept)
    if kept:
        assert d["thread"][-1]["delivery"] == "unsure"
        assert c.post(f"/api/admin/leads/{lid}/reply", json=body).status_code == 424   # сами второй раз не шлём


# ---------------------------------------------------------------- бронь без ответа

def ready():
    with session() as db:
        lid = identity.resolve_lead(db, "email", "ceo@pumps.example").id
    meetings.offer(lid)
    return lid


def notes():
    return " ".join(c[1]["text"] for c in integrations.get("messenger").calls)


@pytest.mark.parametrize("second", ["1", "2"])
def test_lost_answer_never_makes_a_second_meeting(_mocks, second):
    lid = ready()
    _mocks.lose_answer = 1
    with pytest.raises(tools.ToolDenied, match="booking_unclear"):
        tools.calendar_book(lid, "1")
    assert "Проверьте календарь" in notes()
    with pytest.raises(tools.ToolDenied, match="booking_unclear"):
        tools.calendar_book(lid, second)
    assert len(_mocks.bookings) == 1 and not tools.facts_of(lid).get("meeting_at")


def test_after_a_real_failure_the_booking_goes_through(_mocks):
    lid = ready()
    _mocks.fail_next = 1
    with pytest.raises(tools.ToolDenied):
        tools.calendar_book(lid, "1")
    assert tools.calendar_book(lid, "2")["booked"] and len(_mocks.bookings) == 1
    assert not tools.facts_of(lid)["booking_try"]


def test_merge_keeps_the_live_meeting_over_an_empty_value(_mocks):
    old = ready()
    meetings.book(old, "1")
    with session() as db:
        new = identity.resolve_lead(db, "web", SID).id
        identity.set_fact(db, new, "meeting_at", "")
        identity.set_fact(db, new, "company", "Pumps")
        identity.merge(db, new, old, reason="test")
    assert meetings.booked(tools.facts_of(new), datetime.now(UTC)) and tools.facts_of(new)["company"] == "Pumps"
