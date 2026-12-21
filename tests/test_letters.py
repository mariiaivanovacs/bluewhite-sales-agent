"""Оформление писем: ничего из текста не теряется, чужая разметка не проходит, код не попадает в тему."""

import re

import pytest
from bs4 import BeautifulSoup

from app import integrations, letters, proposals, tools
from app.integrations.gmail import GmailMailer
from app.settings import Settings
from channels.email import SIGNATURE, _body, strip_quoted
from tests.test_meetings import lead


def words(s: str) -> list[str]:
    return re.findall(r"\w+", s.replace("\xa0", " "))


def shown(page: str) -> str:
    soup = BeautifulSoup(page, "html.parser")
    for x in soup.select('title, div[style^="display:none"]'):
        x.decompose()
    return soup.body.get_text(" ")


def page(kind, body, lang="ru", subject="Тема"):
    return letters.html(kind, lang, subject, body, SIGNATURE[lang])


@pytest.mark.parametrize("lang", ["ru", "en", "lv"])
@pytest.mark.parametrize("services", [["linkedin_outreach"], ["cold_email", "ai_sdr"]])
def test_proposal_keeps_every_word(lang, services):
    subj, body, *_ = proposals.render(lang, "Olga", {"company": "Filtri & Co"}, services, "выйти в Германию")
    out = page("proposal", body, lang, subj)
    assert words(shown(out)) == words(body + SIGNATURE[lang])
    assert out.count("border-radius:14px;border-collapse:separate;margin") == len(services)   # карточка на услугу
    assert "Filtri &amp; Co" in out and "cid:bw-logo" in out


def test_manager_edit_is_kept_whatever_the_shape():
    body = ("Ольга, добрый день!\n\nLinkedIn Outreach — от 1 200 €/мес\n1. Стратегия\nбез номера: уточним\n\n"
            "Скидок нет\n- пункт один\n- пункт два\nи хвост\n\n\n1. Один\n2) Два\n\nP.S. <b>жду</b>")
    out = page("proposal", body)
    assert words(shown(out)) == words(re.sub(r"\n- ", "\n", body) + SIGNATURE["ru"])
    assert "&lt;b&gt;жду" in out and out.count("<li") == 2


def test_reply_is_a_plain_letter_with_safe_links():
    out = page("reply", "**Да**, [цены](https://bluewhiteagency.com/ru/).\nИсточник: https://bluewhiteagency.com/ru/geo/?a=1&b=2.\n"
                        "[x](javascript:alert(1)) <script>alert(1)</script> \"https://a.example/\"onclick=\"x")
    soup = BeautifulSoup(out, "html.parser")
    assert [a["href"] for a in soup.find_all("a")] == [
        "https://bluewhiteagency.com/ru/", "https://bluewhiteagency.com/ru/geo/?a=1&b=2", "https://a.example/"]
    assert not soup.find("script") and not soup.find("img") and soup.b.text == "Да"
    assert not any(k.startswith("on") for t in soup.find_all(True) for k in t.attrs)
    assert "**" not in out


@pytest.mark.parametrize("lang", ["ru", "en", "lv"])
def test_code_letter(lang, monkeypatch):
    monkeypatch.setattr(tools, "_lang", lambda _: lang)
    lid = lead(ext=f"sess-letters-code-{lang}-01")
    tools.email_request_code(lid, f"{lang}@letters.example")
    sent = integrations.get("mailer").calls[-1][1]
    code = re.search(r"\d{6}", sent["body"])[0]
    assert not re.search(r"\d", sent["subject"]) and "Blue White" in sent["subject"]
    assert f">{code}</td>" in sent["html"] and words(shown(sent["html"])) == words(sent["body"])


def test_mime_has_text_html_and_the_logo_inside():
    m = GmailMailer(Settings(mail_address="a@b.example", mail_app_password="x")).build(
        "c@d.example", "Тема", "Текст", None, page("proposal", "Текст"))
    kinds = [p.get_content_type() for p in m.walk()]
    assert kinds == ["multipart/alternative", "text/plain", "multipart/related", "text/html", "image/png"]
    assert [p["Content-ID"] for p in m.walk() if p.get_content_type() == "image/png"] == ["<bw-logo>"]
    assert _body(m).strip() == "Текст"
    plain = GmailMailer(Settings(mail_address="a@b.example", mail_app_password="x")).build(
        "c@d.example", "Тема", "Текст", None, page("reply", "Текст"))
    assert [p.get_content_type() for p in plain.walk()] == ["multipart/alternative", "text/plain", "text/html"]


def test_booked_call_is_not_asked_for_again():
    free = proposals.render("ru", None, {}, ["ai_search"], None)[1]
    busy = proposals.render("ru", None, {"meeting_at": "2099-01-01T10:00:00+00:00"}, ["ai_search"], None)[1]
    assert "какой день удобен" in free and "какой день удобен" not in busy and "на нашем созвоне" in busy
    assert strip_quoted(free) == free
