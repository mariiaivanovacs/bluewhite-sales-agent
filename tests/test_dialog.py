"""Как бот ведёт разговор: признак B2B, вопрос менеджеру, чужие ссылки, кейсы, тон."""

from datetime import UTC, datetime, timedelta

import pytest

from app import guards, integrations, kb, tools
from app.db import session
from app.embeddings import FakeEmbedder
from app.identity import add_message, set_fact
from app.models import Lead
from jobs import followups
from tests.fakes import calls, fcall, message, triage
from tests.test_agent import facts, run


@pytest.fixture(autouse=True)
def _mocks():
    integrations.get("messenger").calls.clear()


def ask(text, *model, ext="dialog-session-0000000001", **tri):
    return run(text, [triage(**tri), *model], ext=ext)[0]


# ---- B2B

def test_b2b_is_saved_and_scored_without_the_main_model():
    r = ask("Делаем насосы для заводов", message("На какой рынок хотите выйти?"), b2b="yes")
    f = facts(r.lead_id)
    assert f["is_b2b"] == "true" and int(f["score"]) == 20


def test_unknown_does_not_erase_and_facts_from_people_win():
    r = ask("Делаем насосы", message("Понятно. Какой рынок?"), b2b="yes")
    ask("ок", message("Какой рынок вам интересен?"), b2b="unknown")
    assert facts(r.lead_id)["is_b2b"] == "true"
    with session() as db:
        set_fact(db, r.lead_id, "is_b2b", "false", source="manager")
    ask("для заводов", message("Какой рынок вам интересен?"), b2b="yes")
    assert facts(r.lead_id)["is_b2b"] == "false"


def test_b2b_lead_we_know_little_about_is_reminded():
    r = ask("Мы делаем софт для логистики, Роттердам", message("Какой рынок?"), ext="info@soft.example", b2b="yes")
    tools.lead_upsert_facts(r.lead_id, {"niche": "logistics software"})
    with session() as db:
        add_message(db, r.lead_id, "email", "in", "А GEO?", created_at=datetime.now(UTC) - timedelta(hours=1))
        from app.models import ChannelLink
        db.query(ChannelLink).filter(ChannelLink.lead_id == r.lead_id).update({"channel": "email", "external_id": "info@soft.example"})
        c = followups.check(db, db.get(Lead, r.lead_id), datetime.now(UTC) + timedelta(minutes=1))
    assert int(facts(r.lead_id)["score"]) < 30 and c.why != "low score"


# ---- вопрос менеджеру или передача человеку

def handoff(kind):
    return calls(fcall("handoff_to_manager", {"reason": "есть ли возврат", "kind": kind}))


def test_question_keeps_the_agent_in_the_conversation():
    r = ask("Дорого. Деньги вернёте?", handoff("question"), message("Менеджер уточнит. Что для вас результат?"), signal="objection")
    f = facts(r.lead_id)
    assert "возврат" in f["question"] and "handoff" not in f and not r.handoff and f["stage"] != "manager"
    assert integrations.get("messenger").calls


@pytest.mark.parametrize("signal", ["wants_human", "complaint", "existing_client"])
def test_a_person_cannot_be_replaced_by_a_question(signal):
    r = ask("Позовите человека", handoff("question"), message("Передано менеджеру, ответ будет здесь."), signal=signal)
    assert "handoff" in facts(r.lead_id) and r.handoff


# ---- ссылки и тон

def test_links_from_memory_are_rewritten():
    r = ask("Что почитать?", message("Посмотрите liaa.gov.lv и interihotel.com."), message("Начните с одного рынка и покупателя."))
    assert "liaa" not in r.text and r.route == "agent"


def test_known_links_pass():
    ok = ["кейс FoodClub.lv https://bluewhiteagency.com/ru/x/", "наш сайт nord-pumps.de"]
    text = "Прочитал nord-pumps.de. Похожий кейс: FoodClub.lv. Источник: https://bluewhiteagency.com/ru/blog/"
    assert not guards.foreign_links(text, ok) and not guards.foreign_links("Вышло 3.5 раза, т.е. больше, и A/B.test", ok)
    assert guards.foreign_links("см. hubspot.com", ok) == {"hubspot.com"}


@pytest.mark.parametrize("text,bad", [("Если захочешь рассказать, чем занимается ваша компания?", True),
                                      ("Расскажите, чем занимается ваша компания?", False), ("Вы можете выбрать время", False)])
def test_always_formal_russian(text, bad):
    assert ("informal" in guards.check_output(text, "ru", [])) is bad


# ---- кейсы

def test_cases_are_searched_by_industry_and_market_without_the_price_threshold(monkeypatch):
    site = "https://bluewhiteagency.com/ru/portfolio-item/"
    pages = [{"url": site + n + "/", "lang": "ru", "kind": "case", "title": n, "text": (t + " ") * 12} for n, t in
             (("litana", "судостроение металл"), ("klaus", "дома германия"), ("salon", "груминг собак"))]
    kb.ingest(pages, embedder=FakeEmbedder())
    monkeypatch.setattr(kb, "get_embedder", FakeEmbedder)
    monkeypatch.setattr(kb, "CASE_FLOOR", 0.05)
    got = [c["url"] for c in tools.kb_cases("судостроение", "германия")["chunks"]]
    assert site + "litana/" in got and site + "klaus/" in got and len(got) == len(set(got))
