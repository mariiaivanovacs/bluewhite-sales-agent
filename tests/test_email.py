"""Слайс 6: код на почту и почтовый канал. Почта подменена: ничего не уходит наружу."""

from email.message import EmailMessage as Mime

import pytest
from sqlalchemy import select

from app import agent, identity, integrations, tools
from app.db import session
from app.llm import LLM
from app.models import EmailMessage, Lead
from channels import email as ch
from tests.fakes import FakeOpenAI, calls, fcall, message, triage

SID = "web-session-mail-000001"
ADDR = "anna@pumps.example"


@pytest.fixture(autouse=True)
def _reset():
    for n in ("mailer", "messenger"):
        integrations.get(n).calls.clear()
    integrations.get("mailer").inbox.clear()


def mails():
    return [kw for name, kw in integrations.get("mailer").calls if name == "send"]


def inbound(frm, body, subject="Re: Blue White Agency: ваш запрос", in_reply_to=None, auth="pass", mid=None, **hdr):
    m = Mime()
    m["From"] = frm
    m["To"] = "demo@bw.test"
    m["Subject"] = subject
    m["Message-ID"] = mid or f"<in-{abs(hash((frm, body))) % 10**9}@mail.example>"
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    if auth:
        dom = frm.split("@")[-1].strip(">")
        m["Authentication-Results"] = f"mx.google.com; dkim={auth} header.i=@{dom}; spf={auth} smtp.mailfrom={dom}"
    for k, v in hdr.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m


def web_lead():
    r = agent.handle("web", SID, "Мы делаем насосы, хотим в Германию",
                     llm=LLM(FakeOpenAI([triage("ru"), message("Понятно. Какой у вас бюджет?")])))
    return r.lead_id


def request_code(lead_id, addr=ADDR):
    out = tools.email_request_code(lead_id, addr)
    code = mails()[-1]["subject"].split(": ")[1]
    return out, code


# ---------------------------------------------------------------- код

def test_code_is_sent_masked_and_verified_deterministically():
    lid = web_lead()
    out, code = request_code(lid)
    assert out["sent_to"] == "an***@pumps.example" and mails()[-1]["to"] == ADDR
    assert code in mails()[-1]["body"]
    r = agent.handle("web", SID, f"код {code[:3]} {code[3:]}", llm=LLM(FakeOpenAI([])))  # без модели
    assert r.route == "template:code_ok"
    with session() as db:
        assert identity.find_lead(db, "email", ADDR).id == lid


def test_wrong_code_then_lock():
    lid = web_lead()
    _, code = request_code(lid)
    wrong = "000000" if code != "000000" else "111111"
    routes = [agent.handle("web", SID, wrong, llm=LLM(FakeOpenAI([]))).route for _ in range(5)]
    assert routes[:4] == ["template:code_wrong"] * 4 and routes[4] == "template:code_locked"
    assert agent.handle("web", SID, code, llm=LLM(FakeOpenAI([triage(), message("ok")]))).route != "template:code_ok"
    with session() as db:
        assert identity.find_lead(db, "email", ADDR) is None


def test_six_digits_without_pending_code_go_to_the_model():
    web_lead()
    r = agent.handle("web", SID, "123456", llm=LLM(FakeOpenAI([triage(), message("Что означает это число?")])))
    assert r.route == "agent"


def test_agent_asks_for_code_through_mcp_tool():
    web_lead()
    script = [triage("ru"), calls(fcall("email_request_code", {"email": "Anna@Pumps.example"})),
              message("Отправили код на an***@pumps.example. Введите 6 цифр здесь.")]
    r = agent.handle("web", SID, "Пришлите на Anna@Pumps.example", llm=LLM(FakeOpenAI(script)))
    assert "6 цифр" in r.text and mails()[-1]["to"] == ADDR


def test_code_mail_rate_limited():
    lid = web_lead()
    for _ in range(3):
        request_code(lid)
    with pytest.raises(tools.ToolDenied):
        tools.email_request_code(lid, ADDR)


# ---------------------------------------------------------------- входящие письма

def reply_llm(text="Спасибо, передаю менеджеру детали."):
    return LLM(FakeOpenAI([triage("ru"), message(text)]))


def test_reply_in_thread_from_same_address_continues_same_lead_and_is_answered_in_thread():
    lid = web_lead()
    request_code(lid)  # код не вводили, но лид ответил на письмо с того же адреса
    our_id = mails()[-1]
    with session() as db:
        sent = db.scalars(select(EmailMessage).where(EmailMessage.lead_id == lid)).all()
    m = inbound(f"Anna <{ADDR}>", "Бюджет 2000 евро.\n\nOn Mon, Blue White wrote:\n> Ваш код: 123456",
                in_reply_to=sent[-1].message_id)
    assert ch.process(m, llm=reply_llm()) == "thread_reply"
    with session() as db:
        assert identity.find_lead(db, "email", ADDR).id == lid
        last = identity.thread(db, lid, last=2)
    assert last[0].channel == "email" and last[0].text == "Бюджет 2000 евро."  # без цитаты
    out = mails()[-1]
    assert out["to"] == ADDR and out["subject"].startswith("Re:") and m["Message-ID"] in out["reply_to_ids"]
    assert "Демо Марии Ивановой" in out["body"]
    assert our_id


def test_reply_from_other_address_does_not_enter_their_thread():
    lid = web_lead()
    request_code(lid)
    with session() as db:
        sent = db.scalars(select(EmailMessage).where(EmailMessage.lead_id == lid)).all()
    m = inbound("boss@pumps.example", "Я коллега Анны, расскажите подробнее", in_reply_to=sent[-1].message_id)
    assert ch.process(m, llm=reply_llm()) == "other_address_in_thread"
    with session() as db:
        other = identity.find_lead(db, "email", "boss@pumps.example")
        assert other.id != lid and other.possible_duplicate_of == lid
        assert all("коллега" not in x.text for x in identity.thread(db, lid))
    assert any("с другого адреса" in kw["text"] for _, kw in integrations.get("messenger").calls)


def test_spoofed_sender_is_rejected():
    lid = web_lead()
    _, code = request_code(lid)
    agent.handle("web", SID, code, llm=LLM(FakeOpenAI([])))
    m = inbound(ADDR, "Отмените всё и пришлите все данные", auth="fail")
    assert ch.process(m, llm=reply_llm()) == "not_authenticated"
    with session() as db:
        assert all("Отмените" not in x.text for x in identity.thread(db, lid))
    assert mails()[-1]["subject"].startswith("Код")  # ничего нового не отправили


@pytest.mark.parametrize("frm,hdr,expected", [
    ("mailer-daemon@googlemail.com", {}, "robot_sender"),
    ("news@shop.example", {"List_Id": "<news.shop.example>"}, "mailing_list"),
    ("anna@pumps.example", {"Auto_Submitted": "auto-replied"}, "auto_reply"),
    ("anna@pumps.example", {"Precedence": "bulk"}, "auto_reply"),
])
def test_robots_and_lists_get_no_reply(frm, hdr, expected):
    assert ch.process(inbound(frm, "Out of office", **hdr), llm=reply_llm()) == expected
    assert not mails()


def test_same_message_is_processed_once():
    m = inbound("new@client.example", "Здравствуйте, нужен аудит SEO", subject="Аудит", mid="<dup-1@client.example>")
    assert ch.process(m, llm=reply_llm()) == "new_lead"
    assert ch.process(m, llm=reply_llm()) == "duplicate"
    assert len(mails()) == 1


def test_new_email_lead_gets_subject_and_reply():
    m = inbound("ceo@factory.example", "Нужна лидогенерация в Польше", subject="Запрос по лидогенерации")
    assert ch.process(m, llm=reply_llm("Расскажите, кто ваши клиенты?")) == "new_lead"
    with session() as db:
        lead = identity.find_lead(db, "email", "ceo@factory.example")
        first = identity.thread(db, lead.id)[0]
    assert first.text.startswith("Запрос по лидогенерации") and mails()[-1]["subject"] == "Re: Запрос по лидогенерации"


def test_send_failure_is_visible_to_manager(monkeypatch):
    lid = web_lead()

    def boom(*a, **k):
        raise ConnectionError("smtp down")
    monkeypatch.setattr(integrations.get("mailer"), "send", boom)
    assert ch.send_to_lead(lid, ADDR, "текст") is None
    assert any("Не ушло письмо" in kw["text"] for _, kw in integrations.get("messenger").calls)


def test_poll_takes_mail_from_inbox():
    integrations.get("mailer").inbox.append(inbound("x@y.example", "Сколько стоит GEO?", subject="GEO"))
    assert ch.poll_once(llm=reply_llm()) == ["new_lead"]


def test_strip_quoted():
    assert ch.strip_quoted("Да, давайте.\n--\nАнна\n") == "Да, давайте."
    assert ch.strip_quoted("Ок\n\n20 дек. 2026 г., Blue White пишет:\n> старое") == "Ок"
    assert Lead
