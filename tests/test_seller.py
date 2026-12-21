"""Второй режим бота: автоматизации Марии (app/seller.py)."""

import re

import pytest
import yaml

from app import agent, guards, kb, scoring, seller, stages
from app.settings import ROOT

CONF = yaml.safe_load((ROOT / "config" / "seller_automation.yaml").read_text())


@pytest.fixture
def automation(monkeypatch):
    monkeypatch.setattr(seller, "conf", lambda: CONF)


def test_default_seller_is_the_agency():
    assert seller.conf() == {}
    assert "Blue White" in guards.template("greeting", "ru")
    assert kb.NAMESPACE == "bluewhite_public_site_v1"


@pytest.mark.parametrize("lang", ["ru", "en", "lv"])
def test_no_agency_name_in_any_ready_text(automation, lang):
    for name in guards.TEMPLATES:
        text = guards.template(name, lang)
        assert text and not re.search(r"blue ?white|hh\.ru|\bGEO\b", text, re.IGNORECASE), name


def test_mail_texts_lose_the_agency_name(automation):
    from app.tools import CODE_MAIL
    from channels.email import SIGNATURE, SUBJECT
    for t in [*SIGNATURE.values(), *SUBJECT.values(), *(s for s, _ in CODE_MAIL.values())]:
        assert "Blue White" not in seller.brand(t)


def test_cards_point_to_existing_types_and_domains():
    c = seller.cards()
    sol, dom = ({x["id"] for x in c[k]} for k in ("solutions", "domains"))
    assert all(p["solution"] in sol and p["domain"] in dom for p in c["plays"])
    assert {p["id"] for p in c["prices"]} == sol
    assert {p["domain"] for p in c["plays"]} == dom


def test_unconfirmed_case_is_hidden_everywhere(automation, monkeypatch):
    from app import tools
    c = seller.cards()
    monkeypatch.setattr(seller, "cards", lambda: c | {"cases": [x | {"ready": False} for x in c["cases"]]})
    assert not [p for p in seller.pages() if p["kind"] == "case"]
    assert tools.kb_cases("клиника")["chunks"] == []


def test_bot_has_a_name_and_says_it_is_ai(automation):
    for lang, name in (("ru", "Ника, AI"), ("en", "Nika, Maria Ivanova's AI"), ("lv", "Nika, Marijas Ivanovas MI")):
        assert name in guards.template("greeting", lang)


def test_cards_are_not_cut():
    pages = seller.pages()
    assert len(pages) == 39 and len([p for p in pages if p["kind"] == "case"]) == 4
    assert all(len(kb.chunk_page(p)) == 1 for p in pages)   # карточка не разрезана


def test_solutions_by_domain_type_and_unknown():
    clinic = seller.solutions_for("clinics", None)
    assert {a["type"] for a in clinic["automations"]} == {"AI-ассистент продаж", "Запись и бронирование", "Приём заявок и CRM"}
    one = seller.solutions_for("clinics", "booking")["automations"]
    assert len(one) == 1 and one[0]["first_step"]
    no_card = seller.solutions_for("clinics", "payments")   # такой пары карточек нет: тип есть, отрасль честно не подтверждаем
    assert no_card["automations"][0]["title"] == "Оплаты и подписки" and "confirm" in no_card["note"]
    assert len(seller.solutions_for(None, None)["automations"]) == 5


@pytest.mark.parametrize("reply,ok", [
    ("Бот для записи обычно стоит 1 500–3 500 €, срок 2–4 недели.", True),
    ("Запись: от 1 500 до 3 500 €. Точную сумму назовёт Мария.", True),
    ("A booking bot is usually €1,500–€3,500 and takes 2–4 weeks.", True),
    ("Pieraksta bots maksā 1 500–3 500 € un prasa 2–4 nedēļas.", True),
    ("Приём заявок стоит 900–2 500 €, поддержка потом 100–300 € в месяц.", True),
    ("Ваш бюджет 500 € ниже вилки 1 500–3 500 € за запись.", True),
    ("Начать можно с пяти точек на 2 недели.", True),
    ("Запись стоит от 1 500 €.", False), ("Запись стоит 900–2 200 €.", False), ("Запись стоит 1 600–3 500 €.", False),
    ("Запись стоит 1 500–3 500 $.", False), ("Сделаем запись за 500 €.", False), ("Запись и заявки вместе 2 400–6 000 €.", False),
    ("LinkedIn стоит от 1200 € в месяц.", False), ("Обычно это 80 000 руб.", False),
    ("Запись будет готова за 5 дней.", False), ("Срок для записи 1–2 недели.", False),
    ("Запись стоит 1 500–3 500 €, сделаем скидку 10%.", False)])
def test_only_whole_listed_ranges_pass(automation, reply, ok):
    bad = [p for p in guards.check_output(reply, guards.detect_lang(reply), [], said=["бюджет 500 €, бот для записи"])
           if p.startswith(("price", "term", "discount"))]
    assert (not bad) is ok, bad


def test_every_price_card_passes_its_own_filter(automation):
    for p in seller.pages():
        assert not seller.price_problems(p["text"], []), p["title"]


def test_score_counts_process_not_market(automation):
    hot, _ = scoring.score({"process": "запись по телефону", "volume": "40 в день", "current_tools": "YCLIENTS", "role": "владелец"})
    cold, _ = scoring.score({"market": "Germany", "has_outbound_team": "true"})
    assert hot >= 60 and cold == 0


def test_stage_texts_and_prompt_speak_about_automation():
    assert set(CONF["next_step"]) <= set(stages.NEXT_STEP)
    text = (ROOT / "prompts" / CONF["prompt"]).read_text() + (ROOT / "prompts" / CONF["objections"]).read_text()
    assert not re.search(r"blue white|agency|linkedin|proposal_draft", text, re.IGNORECASE)


def test_triage_replacements_still_match_the_original_text():
    assert all(old in agent.TRIAGE_PROMPT for old in CONF["triage"])   # иначе замена молча не сработает


def test_widget_of_the_second_seller_has_no_agency_marks(automation):
    from app.main import widget_js
    js = widget_js().body.decode()
    assert ">BW<" not in js and "\n  Object.assign(T, {" in js and ".tg{display:none!important}" in js
