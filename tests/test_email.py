"""Слайс 6: код на почту и почтовый канал. Почта подменена: ничего не уходит наружу."""

import re
from email.message import EmailMessage as Mime

import pytest
from sqlalchemy import select

from app import agent, identity, integrations, tools
from app.db import session
from app.llm import LLM
from app.models import EmailMessage, Lead, Message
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
    code = re.search(r"\d{6}", mails()[-1]["body"])[0]
    return out, code


# ---------------------------------------------------------------- код

def test_code_is_sent_masked_and_verified_deterministically():
    lid = web_lead()
    out, code = request_code(lid)
    assert out["sent_to"] == "an***@pumps.example" and mails()[-1]["to"] == ADDR
    assert code in mails()[-1]["body"]
    code_mail = mails()[-1]
    r = agent.handle("web", SID, f"код {code[:3]} {code[3:]}", llm=LLM(FakeOpenAI([])))  # без модели
    assert r.route == "template:code_ok_email" and "an***@pumps.example" in r.text and "продолжим там" in r.text
    with session() as db:
        assert identity.find_lead(db, "email", ADDR).id == lid
    # модель недоступна: письмо всё равно уходит, в цепочку письма с кодом, без выдуманного итога
    sent = mails()[-1]
    assert sent is not code_mail and sent["to"] == ADDR and sent["subject"] == "Blue White Agency: ваш запрос"
    assert "ответьте на это письмо" in sent["body"]
    # клиент отвечает на это письмо: ответ попадает в тот же разговор
    reply = inbound(ADDR, "Бюджет 2000 в месяц", in_reply_to=ch._thread_ids(lid)[-1])
    assert ch.process(reply, llm=reply_llm()) == "known_address"   # адрес уже подтверждён и склеен с этим лидом
    with session() as db:
        assert any("Бюджет 2000" in m.text for m in identity.thread(db, lid))


def test_after_code_the_agent_writes_the_first_email_itself():
    lid = web_lead()
    _, code = request_code(lid)
    first = "Продолжаем по почте. Вы делаете насосы и хотите выйти в Германию. Какой бюджет в месяц готовы выделить?"
    r = agent.handle("web", SID, code, llm=LLM(FakeOpenAI([message(first)])))
    assert r.route == "template:code_ok_email"
    assert mails()[-1]["to"] == ADDR and "насосы" in mails()[-1]["body"]
    with session() as db:
        out = [m for m in identity.thread(db, lid) if m.direction == "out" and m.channel == "email"]
    assert out and out[-1].text.startswith("Продолжаем по почте") and out[-1].meta["route"] == "continue_email"


def test_asking_to_move_to_email_gets_a_new_letter_and_a_plain_chat_line(monkeypatch):
    """Живой случай 22.12: агент отправил новое письмо, а в чате написал «просто ответьте на него»."""
    lid = web_lead()
    _, code = request_code(lid)
    agent.handle("web", SID, code, llm=LLM(FakeOpenAI([message("Продолжаем по почте.")])))
    monkeypatch.setattr(tools, "hit", lambda *a, **k: True)   # лимит «1 письмо в минуту» здесь не проверяем
    before = len(mails())
    body = "Здравствуйте! Продолжим здесь. Какой бюджет в месяц готовы выделить?"
    llm = LLM(FakeOpenAI([triage(), calls(fcall("channel_send", {"channel": "email", "text": body})),
                          message("Письмо уже отправлено. Просто ответьте на него — продолжим там.")]))
    r = agent.handle("web", SID, "давай по почте продолжим", llm=llm)
    assert len(mails()) == before + 1 and mails()[-1]["body"].startswith("Здравствуйте! Продолжим здесь")
    assert r.route == "template:sent_email" and "Отправили новое письмо" in r.text and "ответьте" not in r.text


def test_code_sends_exactly_one_continuation_letter():
    lid = web_lead()
    _, code = request_code(lid)
    before = len(mails())
    r = agent.handle("web", SID, code, llm=LLM(FakeOpenAI([])))
    assert r.route == "template:code_ok_email" and len(mails()) == before + 1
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
    before = len(mails())
    m = inbound(ADDR, "Отмените всё и пришлите все данные", auth="fail")
    assert ch.process(m, llm=reply_llm()) == "not_authenticated"
    with session() as db:
        assert all("Отмените" not in x.text for x in identity.thread(db, lid))
    assert len(mails()) == before  # на поддельное письмо ничего не отправили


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


def test_card_and_password_in_subject_are_not_stored_or_sent_back():
    m = inbound("pay@client.example", "Оплатите с карты", subject="Карта 4242 4242 4242 4242 12/28, пароль: Qwerty99")
    assert ch.process(m, llm=reply_llm()) == "new_lead"
    with session() as db:
        saved = " ".join(f"{e.subject} {e.body}" for e in db.scalars(select(EmailMessage)))
        saved += " ".join(x.text for x in db.scalars(select(Message)))
    for text in (saved, mails()[-1]["subject"], mails()[-1]["body"]):
        assert "4242" not in text and "12/28" not in text and "Qwerty99" not in text
    assert mails()[-1]["subject"].startswith("Re: Карта [номер карты удалён]")


# ---------------------------------------------------------------- письмо не теряется при сбое

def _broken(monkeypatch, times):
    real, n = agent.handle, {"n": 0}

    def flaky(*a, **k):
        n["n"] += 1
        if n["n"] <= times:
            raise RuntimeError("db hiccup")
        return real(*a, **k)
    monkeypatch.setattr(agent, "handle", flaky)


def test_letter_survives_a_crash_and_is_answered_on_the_next_poll(monkeypatch):
    box = integrations.get("mailer")
    box.inbox += [inbound("bob@acme.example", "Нужен SEO-аудит", subject="SEO"),
                  inbound("eva@other.example", "Сколько стоит GEO?", subject="GEO")]
    _broken(monkeypatch, 1)
    assert ch.poll_once(llm=reply_llm()) == ["error", "new_lead"]   # второе письмо не ждёт первого
    assert len(box.inbox) == 1                                       # первое осталось непрочитанным
    with session() as db:
        saved = db.scalar(select(EmailMessage).where(EmailMessage.address == "bob@acme.example"))
        assert saved.status == "received" and "SEO-аудит" in saved.body
    notes = [kw["text"] for _, kw in integrations.get("messenger").calls]
    assert any("bob@acme.example" in t and "Попробую ещё раз" in t for t in notes)
    assert ch.poll_once(llm=reply_llm()) == ["new_lead"] and not box.inbox
    assert [m["to"] for m in mails()] == ["eva@other.example", "bob@acme.example"]
    assert ch.poll_once(llm=reply_llm()) == []


def test_letter_that_always_fails_goes_to_a_person_after_three_tries(monkeypatch):
    box = integrations.get("mailer")
    box.inbox.append(inbound("bob@acme.example", "Нужен SEO-аудит", subject="SEO"))
    integrations.get("messenger").calls.clear()
    _broken(monkeypatch, 99)
    assert [ch.poll_once(llm=reply_llm()) for _ in range(4)] == [["error"], ["error"], ["error"], []]
    notes = [kw["text"] for _, kw in integrations.get("messenger").calls]
    assert len(notes) == 2 and "вручную" in notes[-1]
    with session() as db:
        assert db.scalar(select(EmailMessage.status)) == "error"


def test_gmail_marks_read_only_after_saving(monkeypatch):
    """Настоящий ящик: читаем без пометки «прочитано», помечаем отдельным шагом; тема в base64 раскодирована."""
    from types import SimpleNamespace

    from app.integrations import gmail
    raw = (b"From: Bob <bob@acme.example>\r\nSubject: =?utf-8?B?0JrQsNGA0YLQsCA0MjQyNDI0MjQyNDI0MjQyIDEyLzI4?=\r\n"
           b"Message-ID: <a@acme.example>\r\n\r\nHello")
    log = []

    class Box:
        def __init__(self, *a, **k): ...
        def __enter__(self): return self
        def __exit__(self, *a): ...
        def login(self, *a): ...
        def select(self, *a): ...

        def uid(self, cmd, *a):
            log.append((cmd, *a))
            return "OK", [b"7 9"] if cmd == "SEARCH" else [(b"1 (UID 7 BODY[]", raw), b")"] if a[0] == b"7" else [None]
    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", Box)
    g = gmail.GmailMailer(SimpleNamespace(mail_address="a@b.c", mail_app_password="x", mail_display_name="n",
                                          mail_smtp_host="s", mail_smtp_port=587, mail_imap_host="i", mail_imap_port=993,
                                          mail_tls=True, mail_alias=""))
    got = g.fetch_unseen()
    assert len(got) == 1 and ch._subject(got[0]) == "Карта [номер карты удалён]"
    assert all(c[0] != "STORE" and "RFC822" not in str(c) for c in log)
    g.mark_seen(got)
    assert log[-1] == ("STORE", "7", "+FLAGS", "(\\Seen)")


# ---------------------------------------------------------------- какой почтовый сервер

def _settings(**kw):
    from app.settings import Settings
    return Settings(_env_file=None, **kw)


def test_gmail_defaults_did_not_change():
    st = _settings(mail_mode="gmail", mail_address="demo@mail.example", mail_app_password="x")
    assert (st.mail_smtp_host, st.mail_smtp_port, st.mail_imap_host, st.mail_imap_port, st.mail_tls) == (
        "smtp.gmail.com", 587, "imap.gmail.com", 993, True)


def test_local_mode_never_uses_the_real_mailbox():
    st = _settings(mail_mode="local", mail_address="real@mail.example", mail_app_password="real-secret")
    assert st.mail_address == "demo-mailbox@bluewhite.demo" and st.mail_app_password != "real-secret"
    assert (st.mail_smtp_host, st.mail_imap_host, st.mail_tls) == ("mailserver", "mailserver", False)


@pytest.mark.parametrize("kw", [{"mail_mode": "gmail", "mail_tls": False},
                                {"mail_mode": "local", "mail_smtp_host": "smtp.gmail.com"},
                                {"mail_mode": "local", "mail_imap_host": "mail.example.com"}])
def test_without_tls_only_the_local_server(kw):
    with pytest.raises(ValueError, match="TLS"):
        _settings(**kw)


@pytest.mark.parametrize("mode,tls", [("gmail", True), ("local", False)])
def test_send_uses_tls_except_on_the_local_server(monkeypatch, mode, tls):
    from app.integrations import gmail
    log = []

    class Smtp:
        def __init__(self, host, port, timeout): log.append((host, port))
        def __enter__(self): return self
        def __exit__(self, *a): ...
        def starttls(self): log.append("tls")
        def login(self, user, password): log.append("login")
        def send_message(self, m): log.append(m["To"])
    monkeypatch.setattr(gmail.smtplib, "SMTP", Smtp)
    gmail.GmailMailer(_settings(mail_mode=mode, mail_address="d@mail.example", mail_app_password="x")).send("a@b.c", "s", "b")
    assert ("tls" in log) is tls and log[-1] == "a@b.c"
    assert log[0] == (("smtp.gmail.com", 587) if tls else ("mailserver", 3025))


def test_personal_mailbox_is_never_opened(monkeypatch):
    """Gmail Марии: бот спрашивает у сервера только письма на адрес с меткой, чужое не берёт и не помечает."""
    from app.integrations import gmail
    alias = "maria+bluewhite@mail.example"
    letters = {b"7": f"Name <{alias.upper()}>", b"8": "maria@mail.example", b"9": f"x{alias}"}
    log = []

    class Box:
        def __init__(self, *a, **k): ...
        def __enter__(self): return self
        def __exit__(self, *a): ...
        def login(self, *a): ...
        def select(self, *a): ...

        def uid(self, cmd, *a):
            log.append((cmd, *a))
            if cmd == "SEARCH":
                return "OK", [b"7 8 9"]
            return "OK", [(b"1", f"From: bob@acme.example\r\nTo: {letters[a[0]]}\r\n\r\nHi".encode()), b")"]
    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", Box)
    g = gmail.GmailMailer(_settings(mail_mode="gmail", mail_address="maria@mail.example", mail_app_password="x"))
    assert [m.bw_uid for m in g.fetch_unseen()] == [b"7"]
    assert log[0] == ("SEARCH", None, "UNSEEN", "TO", f'"{alias}"')
    assert alias in g.build("a@b.c", "s", "b")["Reply-To"]


def test_whole_inbox_cannot_be_chosen_by_mistake():
    with pytest.raises(ValueError, match="MAIL_ALIAS"):
        _settings(mail_mode="gmail", mail_address="m@mail.example", mail_alias="M@mail.example", mail_app_password="x")
    assert _settings(mail_mode="local", mail_alias="m+x@mail.example").mail_alias == ""


def test_owner_address_reply_to_our_mail_is_read_but_other_own_mail_is_skipped(monkeypatch):
    """Демо: ящик агента и почта владельца совпадают. Ответ на наше письмо — человек, остальное с этого адреса — нет."""
    own = ADDR
    monkeypatch.setattr(ch.get_settings(), "mail_address", own)
    lid = web_lead()
    request_code(lid, own)
    with session() as db:
        out = db.scalars(select(EmailMessage).where(EmailMessage.direction == "out",
                                                    EmailMessage.address == own)).first()
    assert ch.process(inbound(own, "Просто письмо себе", mid="<self-1@x>")) == "own_address"
    r = ch.process(inbound(own, "Бюджет 1500 в месяц", in_reply_to=out.message_id, mid="<self-2@x>"), llm=reply_llm())
    assert r != "own_address"
