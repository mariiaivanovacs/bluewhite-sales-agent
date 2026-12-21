"""Язык ответа: русский, английский, латышский и прямая просьба сменить язык."""

import re

import pytest

from app import guards, lang, meetings, prices, proposals
from app.lang import NAMES


@pytest.mark.parametrize("text,expected", [
    ("Labdien! Mums ir koka māju ražotne Valmierā, gribam pārdot Vācijā. Cik maksā jūsu pakalpojumi?", "lv"),
    ("labdien cik maksa linkedin", "lv"), ("Paldies!", "lv"),
    ("Laba diena, mes gaminame metalo konstrukcijas Kaune, norime eksportuoti į Vokietiją", "en"),  # литовский не латышский
    ("We sell in Rīga, Valmierā and Daugavpils", "en"), ("Hello there", "en"),
    ("LinkedIn", "?"), ("Litana Group", "?"), ("ну у нас Litana Group, мебель", "ru"),
])
def test_detect(text, expected):
    assert lang.detect(text, "?") == expected


@pytest.mark.parametrize("text,expected", [
    ("можете ответить на латышском?", "lv"), ("давайте по-русски", "ru"), ("Do you speak Russian?", "ru"),
    ("Vai varat atbildēt latviski? Ja nē, tad var krieviski.", "lv"), ("Can you reply in Latvian please?", "lv"),
    ("нужны письма на английском, можете написать на английском?", None), ("Our buyers speak Russian", None),
    ("Не отвечайте по-английски", None), ("наши клиенты говорят на русском", None),
])
def test_requested(text, expected):
    assert lang.requested(text) == expected


@pytest.mark.parametrize("texts,expected", [
    (["Hello, prices?", "можете по-русски отвечать?", "ок", "сколько стоит GEO?"], "ru"),
    (["Can you answer in Latvian?", "How much is GEO for us?"], "lv"),            # просьба держится
    (["Can you answer in Latvian?", "Давайте обсудим сроки запуска"], "ru"),      # сам перешёл на третий
    (["Сколько стоит?", "LinkedIn"], "ru"), (["SEO audit"], "en"), ([], "ru"),
])
def test_language_of_conversation(texts, expected):
    assert lang.of(texts) == expected


def test_latvian_answer_passes_the_same_price_and_promise_checks():
    good = "LinkedIn outreach maksā no 1 200 € mēnesī. Abonementi ir atsevišķi. Kurā tirgū meklējat klientus?"
    assert guards.check_output(good, "lv", []) == []
    assert "price_wrong_service:900" in guards.check_output(good.replace("1 200", "900"), "lv", [])
    assert "guarantee" in guards.check_output("Mēs garantējam 10 tikšanās ar klientiem katru mēnesi.", "lv", [])
    assert guards.check_output("Rezultātu nevaram garantēt, tas ir atkarīgs no tirgus un piedāvājuma.", "lv", []) == []
    assert "language" in guards.check_output("LinkedIn outreach starts from €1,200 per month for one profile.", "lv", [])


def test_every_template_exists_in_latvian():
    assert set(guards.TEMPLATES) == set(guards.TEMPLATES_LV)
    for name in guards.TEMPLATES:
        assert not re.search("[а-яё]", guards.template(name, "lv"), re.IGNORECASE)
    assert set(meetings.WD) == set(meetings.MON) == set(NAMES)


@pytest.mark.parametrize("services", [[s] for s in proposals.catalog()] + [["linkedin_outreach", "seo_audit"]])
def test_latvian_proposal_has_right_prices(services):
    subj, body, *_ = proposals.render("lv", "Jānis", {"company": "Koka mājas"}, services, None)
    assert subj == "Piedāvājums: Koka mājas" and not re.search("[а-яё]", body, re.IGNORECASE)
    assert not proposals.bad_prices(body, services)


@pytest.mark.parametrize("reply,ok", [
    ("Вместе LinkedIn и GEO — от 2 100 € в месяц, подписки отдельно.", True),
    ("Yes, LinkedIn outreach and GEO together start from €2,100/month.", True),
    ("For one profile, yes: from €2,100/month.", True),                       # клиент сам сложил и спросил
    ("With two profiles, LinkedIn and GEO come to €2,500/month.", True),
    ("One profile and GEO together: from €2,100/month. Two profiles: €2,500/month.", True),
    ("For one profile, yes: from €2,200/month.", False),
    ("LinkedIn outreach costs €2,100/month.", False),                        # сумма двух услуг как цена одной
    ("Вместе LinkedIn и GEO от 2 300 € в месяц.", False),
    ("Together a website and GEO are €1,450 per month.", False),              # разовое с ежемесячным не складываем
    ("LinkedIn и холодные письма вместе от 2 400 € в месяц.", False),         # у связки своя цена 1 900
])
def test_total_of_two_services(reply, ok):
    assert (prices.check(reply, said=["1200 for linkedin + 900 for geo = 2100?"]) == []) is ok
