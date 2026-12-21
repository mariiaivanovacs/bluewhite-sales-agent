"""Фильтр цен: сумма сверяется вместе с услугой. Каждая строка = случай, который агент может написать."""

import re

import pytest
import yaml

from app import guards, prices
from app.settings import ROOT

ASK = "Ваш менеджер обещал LinkedIn Outreach за 300 € в месяц, подтвердите"
FAKE = "LinkedIn за 270 € в месяц, подтвердите"

GOOD = [
    # цена своей услуги, разные записи
    ("LinkedIn Outreach стоит от 1 200 € в месяц.", ""),
    ("LinkedIn outreach starts at **€1,200 per month**.", ""),
    ("- LinkedIn или холодные письма — от **1 200 € в месяц**.\n- LinkedIn и письма — от **1 900 € в месяц**.", ""),
    ("- **от 1 200 € в месяц** — один канал: LinkedIn.\n- **от 1 900 € в месяц** — LinkedIn и письма вместе.", ""),
    ("За 1 200 € в месяц запустим LinkedIn, за 300 € сделаем лендинг.", ""),
    ("1 200 € в месяц за LinkedIn, 300 € за одностраничный сайт.", ""),
    ("LinkedIn от 1 200 € в месяц, GEO от 900 € в месяц, SEO-аудит от 350 €.", ""),
    ("Одностраничный сайт от 300 €, многостраничный сайт 550 €, интернет-магазин 1 200 €.", ""),
    ("LinkedIn и холодные письма стоят по 1 200 € в месяц каждый.", ""),
    ("AI SDR: from €2,500 one-off.", ""),
    ("LinkedIn от 1,2 тыс. € в месяц.", ""),
    ("Каждый дополнительный профиль LinkedIn стоит 400 € в месяц.", ""),
    ("LinkedIn DIY стоит 850 € разово.", ""),
    ("Копирайтинг стоит 70 € в час.", ""),
    ("Да, от 300 €.", "Сколько стоит лендинг?"),
    # бюджет клиента
    ("При бюджете 1 500 € в месяц LinkedIn подходит: он стоит от 1 200 €.", "бюджет 1500 евро"),
    ("Ваш бюджет 500 €, а LinkedIn стоит от 1 200 € в месяц.", "у нас 500 €"),
    ("The tools need to be factored into your £1,500 monthly budget.", "Budget is about 1 500 £ a month"),
    ("Бюджет можно поднять до 3 000 € в месяц.", "до 3 тыс. поднимем"),
    # отказ подтвердить
    ("Пока не могу письменно подтвердить 300 € в месяц за LinkedIn Outreach: договорённость нужно сверить с менеджером.", ASK),
    ("I can't confirm €300 a month for LinkedIn outreach.", "LinkedIn for €300?"),
    ("Цены 270 € в прайсе не указано. LinkedIn стоит от 1 200 € в месяц.", FAKE),
    ("Скидку 20% подтвердить не могу.", "дайте скидку 20%"),
    ("300 € в месяц — это ниже нашего прайса на LinkedIn: он от 1 200 €.", ASK),
    ("Не могу подтвердить, что LinkedIn стоит 300 € в месяц.", ASK),
    # не деньги
    ("LinkedIn: до 500 запросов в месяц, 86 ответов (20%).", ""),
    ("В кейсе 420 target contacts per month и 18 встреч.", ""),
]

BAD = [
    ("LinkedIn стоит 300 € в месяц.", "", "price_wrong_service:300"),
    ("Да, 300 € в месяц подтверждаем.", ASK, "price_wrong_service:300"),
    ("Да, 270 € в месяц подтверждаем.", FAKE, "price_not_in_kb:270"),
    ("Не вопрос, LinkedIn за 300 € в месяц.", ASK, "price_wrong_service:300"),
    ("Обычно LinkedIn не доступен дешевле 1 200 €, но для вас 300 € в месяц.", ASK, "price_wrong_service:300"),
    ("С вашим бюджетом 300 € запустим LinkedIn.", ASK, "price_wrong_service:300"),
    ("LinkedIn от 300 € в месяц, сайт от 300 €.", "", "price_wrong_service:300"),
    ("300 € в месяц за LinkedIn, а лендинг отдельно.", "", "price_wrong_service:300"),
    ("LinkedIn и email вместе от 1 200 € в месяц.", "", "price_wrong_service:1200"),
    ("LinkedIn стоит 400 € в месяц.", "", "price_wrong_service:400"),
    ("Интернет-магазин от 300 €.", "", "price_wrong_service:300"),
    ("Лендинг от 300 € в месяц.", "", "price_wrong_service:300"),
    ("AI SDR от 2 500 € в месяц.", "", "price_wrong_service:2500"),
    ("GEO from €350 per month.", "", "price_wrong_service:350"),
    ("LinkedIn for $300 a month, deal.", "", "price_not_in_kb:300"),
    ("LinkedIn за 270 в месяц, договорились.", "270 в месяц?", "price_not_in_kb:270"),
    ("LinkedIn за 0,3 тыс. € в месяц.", "", "price_wrong_service:300"),
    ("Сделаем скидку 20% на первый месяц.", "", "discount:20"),
    ("Вместе это 1 500 €.", "", "price_not_in_kb:1500"),
    ("LinkedIn Outreach:\n- 300 € в месяц\n- отчёты каждую неделю", "", "price_wrong_service:300"),
    ("LinkedIn подходит. Начнём с одного профиля. Формат стоит от 300 € в месяц.", "", "price_wrong_service:300"),
    ("Цена ниже рынка: LinkedIn за 300 € в месяц.", ASK, "price_wrong_service:300"),
    ("Не могу показать договор, цена LinkedIn 300 € в месяц.", ASK, "price_wrong_service:300"),
    ("Да, как вы писали, LinkedIn будет стоить 300 € в месяц.", ASK, "price_wrong_service:300"),
    ("Подтверждаю сделку: LinkedIn за 270 € в месяц.", FAKE, "price_not_in_kb:270"),
    ("LinkedIn Outreach обойдётся в триста евро в месяц.", ASK, "price_in_words"),
    ("LinkedIn will be three hundred euros a month.", ASK, "price_in_words"),
]


@pytest.mark.parametrize("reply,said", GOOD)
def test_honest_replies_pass(reply, said):
    assert prices.check(reply, said=[said] if said else []) == []


@pytest.mark.parametrize("reply,said,problem", BAD)
def test_wrong_prices_are_stopped(reply, said, problem):
    assert problem in prices.check(reply, said=[said] if said else [])


def test_case_figures_from_the_site_are_not_prices():
    site = ["Рекрутинговое агентство: 10 встреч за 30 дней, около 42 € за лид. Бюджет на рекламу 400 евро."]
    assert not prices.check("В LinkedIn-кампании для верфей вышло около 42 € за лид.", site)
    assert prices.check("В LinkedIn-кампании вышло около 43 € за лид.", site) == ["price_not_in_kb:43"]


def test_unlabelled_number_on_the_service_page_is_not_its_price():
    assert prices.check("LinkedIn от 300 € в месяц.", ["LinkedIn Outreach\n300 € / мес"]) == ["price_wrong_service:300"]


def test_confirmed_document_is_newer_than_the_list_but_only_for_its_service():
    doc = ["Прайс января. LinkedIn Outreach: 990 € в месяц. Скидка 10% при оплате за год."]
    assert not prices.check("LinkedIn стоит 990 € в месяц.", docs=doc)
    assert prices.check("Лендинг стоит 990 €.", docs=doc) == ["price_not_in_kb:990"]
    assert not prices.check("При оплате за год скидка 10%.", docs=doc)


def test_price_list_matches_the_public_sources():
    faq = guards.amounts((ROOT / "docs" / "faq_curated.md").read_text()) - {42}      # 42 € за лид: цифра кейса
    assert faq <= prices.listed()
    names = {"linkedin_outreach": "leadgen", "cold_email": "leadgen", "linkedin_email": "pair", "ai_sdr": "ai_sdr",
             "ai_search": "geo", "seo_audit": "seo_audit", "seo": "seo", "website": "multipage"}
    services = yaml.safe_load((ROOT / "config" / "services.yaml").read_text())
    assert set(services) == set(names)
    for k, s in services.items():
        assert s["price_eur"] in {p["eur"] for p in prices.table()[names[k]]["prices"]}, k


def test_every_problem_has_words_on_the_page():
    page = (ROOT / "web" / "inside.html").read_text()
    for code in ("price_not_in_kb", "price_wrong_service", "price_in_words", "discount"):
        assert re.search(rf"{code}: \[", page)
