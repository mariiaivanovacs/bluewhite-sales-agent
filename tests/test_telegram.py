"""Слайс 5: Telegram и переход из веба. Bot API подменён: ничего не уходит наружу."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app import identity
from app.db import session
from app.llm import LLM
from app.main import app
from app.models import HandoffToken, Message
from app.settings import get_settings
from channels import telegram
from tests.fakes import FakeOpenAI, calls, fcall, message, triage

SID = "web-session-tg-00000001"
UID = 777001


class FakeBot(telegram.Bot):
    def __init__(self):
        self.sent, self.actions = [], []

    def call(self, method, **p):
        (self.sent if method == "sendMessage" else self.actions).append(p)
        return {}


def upd(text, uid=UID, chat_type="private"):
    return {"update_id": 1, "message": {"chat": {"id": uid, "type": chat_type},
                                        "from": {"id": uid, "is_bot": False, "language_code": "ru"}, "text": text}}


@pytest.fixture(autouse=True)
def _bot_name(monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_bot_username", "bluewhite_demo_bot")


def web_lead_with_facts():
    """Лид начал на сайте: рассказал про нишу, рынок и бюджет."""
    script = [triage("ru"),
              calls(fcall("lead_upsert_facts", {"facts": {"niche": "промышленные насосы", "market": "Germany",
                                                          "budget_eur_month": 1500, "is_b2b": True}})),
              message("Понятно: насосы, выход на Германию. Кто принимает решение о закупке у ваших клиентов?")]
    from app import agent
    r = agent.handle("web", SID, "Делаем промышленные насосы, хотим в Германию, бюджет 1500 евро",
                     llm=LLM(FakeOpenAI(script)))
    return r.lead_id


def link(client):
    r = client.post("/api/handoff/telegram", json={"session_id": SID})
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    assert url.startswith("https://t.me/bluewhite_demo_bot?start=")
    return url.split("start=")[1]


def test_handoff_link_needs_existing_conversation():
    with TestClient(app, headers={"X-BW-Panel": "1"}) as c:
        assert c.post("/api/handoff/telegram", json={"session_id": "nobody-here-0000000001"}).status_code == 404
        assert c.post("/api/handoff/telegram", json={"session_id": "bad id"}).status_code == 422


def test_start_with_token_continues_the_same_conversation_and_agent_remembers():
    lead_id = web_lead_with_facts()
    with TestClient(app, headers={"X-BW-Panel": "1"}) as c:
        token = link(c)
    bot = FakeBot()
    fake = FakeOpenAI([message("Продолжим здесь. Вы говорили про насосы и выход на Германию с бюджетом "
                               "1 500 € в месяц. Кто у ваших клиентов принимает решение о закупке?")])
    telegram.handle_update(bot, upd(f"/start {token}"), llm=LLM(fake))

    assert "Германию" in bot.sent[-1]["text"] and bot.sent[-1]["parse_mode"] == "HTML"
    with session() as db:
        assert identity.find_lead(db, "telegram", str(UID)).id == lead_id  # тот же лид, не новый
        texts = [m.text for m in identity.thread(db, lead_id, last=20)]
    assert any("насосы" in t for t in texts) and texts[-1].startswith("Продолжим здесь")
    sent_to_model = json.dumps(fake.calls[0]["input"], ensure_ascii=False)
    assert "промышленные насосы" in sent_to_model and "budget_eur_month" in sent_to_model
    assert "moved this same conversation to telegram" in sent_to_model

    # дальше обычный разговор в Telegram, в той же ленте
    fake2 = FakeOpenAI([triage("ru"), message("Отлично, тогда предлагаю короткий созвон.")])
    telegram.handle_update(bot, upd("Решает технический директор"), llm=LLM(fake2))
    with session() as db:
        last = identity.thread(db, lead_id, last=2)
    assert [(m.channel, m.direction) for m in last] == [("telegram", "in"), ("telegram", "out")]


@pytest.mark.parametrize("case", ["invalid", "expired", "used", "web_target"])
def test_bad_token_does_not_merge(case):
    lead_id = web_lead_with_facts()
    with session() as db:
        token = identity.issue_handoff(db, lead_id, "web" if case == "web_target" else "telegram")
        if case == "expired":
            db.execute(update(HandoffToken).values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))
        if case == "used":
            identity.redeem_handoff(db, token, "telegram", "999999")
    bot = FakeBot()
    telegram.handle_update(bot, upd(f"/start {'x' * 32 if case == 'invalid' else token}"),
                           llm=LLM(FakeOpenAI([])))
    assert "устарела или уже использована" in bot.sent[-1]["text"]
    with session() as db:
        assert identity.find_lead(db, "telegram", str(UID)) is None  # не склеилось и не создалось


def test_plain_start_greets_new_lead_and_groups_are_ignored():
    bot = FakeBot()
    telegram.handle_update(bot, upd("/start"), llm=LLM(FakeOpenAI([])))
    assert "В какой нише" in bot.sent[-1]["text"]
    with session() as db:
        assert identity.find_lead(db, "telegram", str(UID)) is not None
    telegram.handle_update(bot, upd("привет", uid=-100, chat_type="group"), llm=LLM(FakeOpenAI([])))
    assert len(bot.sent) == 1


def test_non_text_gets_a_polite_note():
    bot = FakeBot()
    u = upd("x")
    del u["message"]["text"]
    telegram.handle_update(bot, u, llm=LLM(FakeOpenAI([])))
    assert "только текст" in bot.sent[-1]["text"]


def test_resume_falls_back_to_template_when_model_fails():
    lead_id = web_lead_with_facts()
    with session() as db:
        token = identity.issue_handoff(db, lead_id, "telegram")
    bot = FakeBot()
    telegram.handle_update(bot, upd(f"/start {token}"), llm=LLM(FakeOpenAI([])))  # пустой сценарий: модель «упала»
    assert bot.sent[-1]["text"].startswith("Продолжим здесь")
    with session() as db:
        assert identity.find_lead(db, "telegram", str(UID)).id == lead_id
        msgs = db.scalars(select(Message).where(Message.lead_id == lead_id).order_by(Message.id)).all()
        assert msgs[-1].meta["route"] == "template:resume"


def test_html_escaping_and_split():
    assert telegram.to_html("**Цена** <script> & ok") == "<b>Цена</b> &lt;script&gt; &amp; ok"
    parts = telegram.split("a" * 9000)
    assert [len(p) for p in parts] == [4000, 4000, 1000]
