"""Слайс 9: предложение и одобрение. Номера в именах = номера случаев в docs/proposals.md."""

import json
import re

import pytest
from fastapi.testclient import TestClient

from app import identity, integrations, proposals, tools
from app.db import session
from app.models import Message, Proposal
from app.settings import get_settings
from channels import telegram
from tests.test_telegram import FakeBot

MGR = "555000"


@pytest.fixture(autouse=True)
def _mocks(monkeypatch):
    integrations.get("mailer").calls.clear()
    integrations.get("messenger").calls.clear()
    monkeypatch.setattr(get_settings(), "manager_chat_id", MGR)


def lead(ext="sess-prop-000000000001", email="anna@nordpump.lv", **f):
    with session() as db:
        lid = identity.resolve_lead(db, "web", ext).id
        identity.add_message(db, lid, "web", "in", "Пришлите предложение")
        for k, v in {"company": "Nordpump", "niche": "насосы", "market": "Германия", **f}.items():
            identity.set_fact(db, lid, k, str(v))
        if email:
            identity._link_proven(db, identity._active(db, lid), "email", email, reason="test")
    return lid


def sent_mail():
    return [kw for op, kw in integrations.get("mailer").calls if op == "send"]


def test_every_catalog_price_is_on_the_agency_site():
    """Цены в каталоге = цены с сайта (база знаний), иначе предложение врёт."""
    from pathlib import Path
    texts = {}
    for f in Path("data/kb_raw").glob("*.json"):
        d = json.loads(f.read_text())
        texts[d.get("url")] = re.sub(r"\s+", " ", d.get("text", ""))
    for sid, s in proposals.catalog().items():
        page = texts.get(s["source"], "")
        price = f"{s['price_eur']:,}".replace(",", " ")
        assert re.search(rf"(?<!\d){re.escape(price)}\s?€|(?<!\d){s['price_eur']}\s?€", page), sid


def test_draft_uses_catalog_prices_and_waits_for_manager():
    lid = lead(budget_eur_month=2000)
    out = proposals.draft(lid, ["linkedin_email"], "встречи с производителями в Германии")
    assert out["status"] == "pending_manager_review" and out["flags"] == []
    with session() as db:
        p = db.get(Proposal, out["proposal_id"])
        assert p.status == "pending" and p.monthly_eur == 1900 and "1 900 €" in p.body
    assert sent_mail() == []                                        # без одобрения письмо не уходит
    note = integrations.get("messenger").calls[-1][1]
    assert note["chat_id"] == "manager" and ("✅ Отправить", f"prop:send:{out['proposal_id']}") in note["buttons"]


def test_case1_unknown_service_is_refused():
    lid = lead()
    with pytest.raises(tools.ToolDenied):
        tools.proposal_draft(lid, ["crypto_pump"])


def test_case2_manager_edit_with_price_off_list_is_blocked():
    lid = lead()
    pid = proposals.draft(lid, ["cold_email"])["proposal_id"]
    with pytest.raises(proposals.ProposalDenied, match="999"):
        proposals.save(pid, "Предложение", "Специально для вас 999 € в месяц")
    proposals.save(pid, "Предложение", "Cold Email Outreach от 1 200 €/мес, SEO-аудит 350 € в подарок не даём")
    with session() as db:
        assert db.get(Proposal, pid).edited


def test_case3_no_email_cannot_be_sent():
    lid = lead(ext="sess-prop-noemail000001", email=None)
    out = proposals.draft(lid, ["seo_audit"])
    assert "no_email" in out["flags"] and "email_request_code" in out["next"]
    with pytest.raises(proposals.ProposalDenied, match="no confirmed email"):
        proposals.send(out["proposal_id"], "panel")
    assert sent_mail() == []


def test_case4_new_draft_replaces_pending():
    lid = lead()
    a = proposals.draft(lid, ["cold_email"])["proposal_id"]
    b = proposals.draft(lid, ["linkedin_outreach"])["proposal_id"]
    with session() as db:
        assert db.get(Proposal, a).status == "replaced" and db.get(Proposal, b).status == "pending"


def test_case5_send_once_then_summary_in_chat_and_crm():
    lid = lead(budget_eur_month=1500)
    pid = proposals.draft(lid, ["linkedin_outreach"])["proposal_id"]
    assert proposals.send(pid, "panel")["status"] == "sent"
    assert proposals.send(pid, "telegram")["already"] is True       # второе нажатие ничего не шлёт
    mails = sent_mail()
    assert len(mails) == 1 and mails[0]["to"] == "anna@nordpump.lv" and "1 200 €" in mails[0]["body"]
    with session() as db:
        msgs = db.query(Message).filter(Message.lead_id == lid).order_by(Message.id).all()
        assert msgs[-1].channel == "web" and "Отправили предложение" in msgs[-1].text and "an***@" in msgs[-1].text
        assert db.get(Proposal, pid).decided_by == "panel"


def test_case6_mail_failure_is_visible_and_retry_works(monkeypatch):
    lid = lead()
    pid = proposals.draft(lid, ["seo"])["proposal_id"]
    m = integrations.get("mailer")
    orig = m.send
    monkeypatch.setattr(m, "send", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("smtp down")))
    assert proposals.send(pid, "panel")["status"] == "failed"
    with session() as db:
        assert db.get(Proposal, pid).status == "failed"
    monkeypatch.setattr(m, "send", orig)
    assert proposals.send(pid, "panel")["status"] == "sent"


def test_case7_budget_below_price_is_flagged():
    lid = lead(budget_eur_month=800)
    assert "budget_below_price" in proposals.draft(lid, ["linkedin_email"])["flags"]


def test_case8_noise_lead_gets_no_proposal():
    lid = lead(lead_type="vendor_spam")
    with pytest.raises(proposals.ProposalDenied):
        proposals.draft(lid, ["seo"])


def test_case9_english_lead_gets_english_letter():
    lid = lead(ext="sess-prop-english000001")
    with session() as db:
        identity._active(db, lid).language = "en"
    pid = proposals.draft(lid, ["ai_search"])["proposal_id"]
    with session() as db:
        p = db.get(Proposal, pid)
        assert p.lang == "en" and "from 900 €/month" in p.body and p.subject == "Proposal for Nordpump"


def test_case10_11_telegram_buttons_manager_only():
    lid = lead()
    pid = proposals.draft(lid, ["cold_email"])["proposal_id"]
    bot = FakeBot()
    cq = {"id": "q1", "from": {"id": 999}, "data": f"prop:send:{pid}", "message": {"chat": {"id": 999}}}
    telegram.handle_update(bot, {"update_id": 5, "callback_query": cq})
    assert sent_mail() == []                                         # не менеджер: ничего
    cq["from"]["id"] = int(MGR)
    cq["data"] = f"prop:edit:{pid}"
    telegram.handle_update(bot, {"update_id": 6, "callback_query": cq})
    assert f"Правка предложения #{pid}" in bot.sent[-1]["text"] and sent_mail() == []
    cq["data"] = f"prop:send:{pid}"
    telegram.handle_update(bot, {"update_id": 7, "callback_query": cq})
    assert len(sent_mail()) == 1 and "Отправлено клиенту" in bot.sent[-1]["text"]


def test_case12_rejected_sends_nothing_and_agent_knows():
    lid = lead()
    pid = proposals.draft(lid, ["website"])["proposal_id"]
    assert proposals.status_for_agent(lid).startswith("drafted")
    proposals.reject(pid, "panel")
    assert sent_mail() == [] and "manager" in proposals.status_for_agent(lid)
    with pytest.raises(proposals.ProposalDenied):
        proposals.send(pid, "panel")


def test_price_detection():
    assert proposals.bad_prices("Итого 1 550 € разово", ["website", "seo_audit"]) == {1550}
    assert proposals.bad_prices("Итого 900 €", ["website", "seo_audit"]) == set()   # сумма выбранных услуг


def test_admin_panel_edit_send_flow():
    from app.main import app
    c = TestClient(app, headers={"X-BW-Panel": "1"})
    lid = lead()
    pid = proposals.draft(lid, ["cold_email"])["proposal_id"]
    d = c.get(f"/api/admin/leads/{lid}").json()["proposal"]
    assert d["id"] == pid and d["can_send"] and d["status"] == "pending"
    assert c.put(f"/api/admin/proposals/{pid}", json={"subject": "S", "body": "Скидка 500 €"}).status_code == 409
    assert c.put(f"/api/admin/proposals/{pid}", json={"subject": "S", "body": d["body"] + "\nP.S."}).status_code == 200
    assert c.post(f"/api/admin/proposals/{pid}/send").json()["status"] == "sent"
    assert c.get(f"/api/admin/leads/{lid}").json()["proposal"]["status"] == "sent"



def test_agent_drafts_via_tool_and_next_turn_knows_status():
    from app import agent
    from tests.fakes import calls, fcall, message, triage
    from tests.test_agent import facts, run
    ext = "sess-prop-agent-000001"
    lid = lead(ext=ext, budget_eur_month=2000, role="owner", score=80)
    r, _ = run("Пришлите, пожалуйста, коммерческое предложение на LinkedIn и email", [
        triage("ru"), calls(fcall("proposal_draft", {"services": ["linkedin_email"], "goal": "встречи в Германии"})),
        message("Готово: менеджер проверит предложение и пришлёт его на вашу почту.")], ext=ext)
    assert r.route == "agent" and sent_mail() == []
    with session() as db:
        assert db.query(Proposal).filter(Proposal.lead_id == lid, Proposal.status == "pending").count() == 1
    note = agent._context_note("web", "ru", facts(lid), lead_id=lid)["content"]
    assert "proposal_status: drafted, a manager is reviewing it" in note


def test_widget_shows_summary_not_whole_letter():
    from app.main import app
    lid = lead(ext="sess-prop-widget-000001")
    proposals.send(proposals.draft(lid, ["seo_audit"])["proposal_id"], "panel")
    msgs = TestClient(app, headers={"X-BW-Panel": "1"}).post("/api/history", json={"session_id": "sess-prop-widget-000001"}).json()["messages"]
    assert "Отправили предложение" in msgs[-1]["text"] and not any("Здравствуйте" in m["text"] for m in msgs)


def test_manager_chat_is_not_a_lead():
    bot = FakeBot()
    telegram.handle_update(bot, {"update_id": 9, "message": {"chat": {"id": int(MGR), "type": "private"},
                                 "from": {"id": int(MGR), "is_bot": False}, "text": "/start"}})
    assert "рабочий бот менеджера" in bot.sent[-1]["text"]
    with session() as db:
        assert identity.find_lead(db, "telegram", MGR) is None


def test_separate_manager_bot(monkeypatch):
    """С отдельным ботом менеджера клиентский бот обслуживает всех как клиентов, а служебный пускает только менеджера."""
    monkeypatch.setattr(get_settings(), "manager_bot_token", "fake-manager-token")
    client_bot, mgr_bot = FakeBot(), FakeBot()
    me = {"chat": {"id": int(MGR), "type": "private"}, "from": {"id": int(MGR), "is_bot": False}, "text": "/start"}
    telegram.handle_update(client_bot, {"update_id": 1, "message": me})
    with session() as db:
        assert identity.find_lead(db, "telegram", MGR) is not None          # в клиентском боте менеджер = обычный клиент
    telegram.handle_manager_update(mgr_bot, {"update_id": 2, "message": me})
    assert "рабочий бот менеджера" in mgr_bot.sent[-1]["text"]
    stranger = {**me, "chat": {"id": 42, "type": "private"}, "from": {"id": 42, "is_bot": False}}
    telegram.handle_manager_update(mgr_bot, {"update_id": 3, "message": stranger})
    assert "служебный бот" in mgr_bot.sent[-1]["text"]
    lid = lead(ext="sess-prop-mgrbot-000001")
    pid = proposals.draft(lid, ["seo_audit"])["proposal_id"]
    cq = {"id": "q", "from": {"id": int(MGR)}, "data": f"prop:send:{pid}", "message": {"chat": {"id": int(MGR)}, "message_id": 5}}
    telegram.handle_manager_update(mgr_bot, {"update_id": 4, "callback_query": cq})
    assert len(sent_mail()) == 1 and any("editMessageReplyMarkup" in str(a) or a.get("message_id") == 5 for a in mgr_bot.actions)


# ---------------------------------------------------------------- правка письма прямо в боте менеджера

GOOD = "Здравствуйте!\n\nПредлагаем Cold Email Outreach от 1 200 €/мес. Начнём в феврале, первые письма через две недели."


@pytest.fixture
def mgr(monkeypatch):
    monkeypatch.setattr(get_settings(), "manager_bot_token", "fake-manager-token")
    telegram.EDITING.clear()
    bot = FakeBot()

    def press(action, pid):
        telegram.handle_manager_update(bot, {"update_id": 1, "callback_query": {
            "id": "q", "from": {"id": int(MGR)}, "data": f"prop:{action}:{pid}",
            "message": {"chat": {"id": int(MGR)}, "message_id": 5}}})

    def say(text, reply_to=None):
        m = {"chat": {"id": int(MGR), "type": "private"}, "from": {"id": int(MGR), "is_bot": False}, "text": text}
        if reply_to:
            m["reply_to_message"] = {"text": reply_to}
        telegram.handle_manager_update(bot, {"update_id": 2, "message": m})
        return bot.sent[-1]["text"]
    bot.press, bot.say = press, say
    return bot


def prop(pid):
    with session() as db:
        p = db.get(Proposal, pid)
        return p.status, p.subject, p.body, p.edited


def cards():
    return [kw for op, kw in integrations.get("messenger").calls if op == "send" and kw.get("buttons")]


def test_edit_in_bot_then_send_delivers_the_edited_letter(mgr):
    pid = proposals.draft(lead(), ["cold_email"])["proposal_id"]
    mgr.press("edit", pid)
    assert "<pre>Тема: Предложение для Nordpump" in mgr.sent[-2]["text"] and mgr.sent[-1]["reply_markup"]["force_reply"]
    assert "Сохранено" in mgr.say("Тема: Новая тема\n\n" + GOOD)
    assert prop(pid) == ("pending", "Новая тема", GOOD, True) and sent_mail() == []   # само ничего не ушло
    assert GOOD in cards()[-1]["text"] and "с вашей правкой" in cards()[-1]["text"]
    mgr.press("send", pid)
    assert sent_mail()[0]["subject"] == "Новая тема" and "первые письма через две недели" in sent_mail()[0]["body"]


def test_edit_without_subject_line_keeps_old_subject(mgr):
    pid = proposals.draft(lead(), ["cold_email"])["proposal_id"]
    mgr.press("edit", pid)
    mgr.say(GOOD)
    assert prop(pid)[1:3] == ("Предложение для Nordpump", GOOD)


def test_edit_bad_price_is_refused_and_editing_goes_on(mgr):
    pid = proposals.draft(lead(), ["cold_email"])["proposal_id"]
    mgr.press("edit", pid)
    assert "такой цены: 999" in mgr.say(GOOD.replace("1 200", "999")) and not prop(pid)[3]
    assert "Сохранено" in mgr.say(GOOD)


@pytest.mark.parametrize("text", ["ок", "Тема: Только тема, без самого письма вообще", "я" * 3600, None])
def test_edit_refuses_what_is_not_a_whole_letter(mgr, text):
    pid = proposals.draft(lead(), ["cold_email"])["proposal_id"]
    mgr.press("edit", pid)
    assert "Сохранено" not in mgr.say(text)
    assert not prop(pid)[3] and telegram.EDITING[MGR] == pid


def test_edit_cancel_keeps_text_and_returns_card(mgr):
    pid = proposals.draft(lead(), ["cold_email"])["proposal_id"]
    mgr.press("edit", pid)
    n = len(cards())
    assert "отменена" in mgr.say("/cancel") and not prop(pid)[3] and len(cards()) == n + 1
    assert "рабочий бот" in mgr.say(GOOD)                      # правка закрыта: текст больше ничего не меняет


def test_edit_survives_bot_restart_through_reply(mgr):
    pid = proposals.draft(lead(), ["cold_email"])["proposal_id"]
    mgr.press("edit", pid)
    prompt = mgr.sent[-1]["text"]
    telegram.EDITING.clear()                                   # бот перезапустили
    assert "Сохранено" in mgr.say(GOOD, reply_to=prompt)


def test_edit_after_decision_or_new_version_is_refused(mgr):
    lid = lead()
    pid = proposals.draft(lid, ["cold_email"])["proposal_id"]
    mgr.press("edit", pid)
    proposals.send(pid, "panel")                               # пока правили, отправили из панели
    assert "уже отправлено" in mgr.say(GOOD) and GOOD not in prop(pid)[2]
    old = proposals.draft(lid, ["seo"])["proposal_id"]
    proposals.draft(lid, ["website"])
    mgr.press("edit", old)
    assert "заменено новой версией" in mgr.sent[-1]["text"]


def test_card_shows_the_whole_letter(mgr):
    pid = proposals.draft(lead(), ["cold_email"])["proposal_id"]
    proposals.save(pid, "Тема", GOOD + "\n" + "Подробности этапа. " * 120 + "КОНЕЦ")
    proposals._notify_manager(pid)
    assert "КОНЕЦ" in cards()[-1]["text"]


# ---------------------------------------------------------------- цена вместе с услугой

def test_every_catalog_proposal_passes_its_own_price_check():
    ids = list(proposals.catalog())
    combos = [[a] for a in ids] + [[a, b] for a in ids for b in ids if a != b]
    for lang in ("ru", "en"):
        for services in combos:
            subj, body, *_ = proposals.render(lang, "Анна", {"company": "Nordpump"}, services, "20 заявок в месяц")
            assert proposals.bad_prices(subj + "\n" + body, services) == set(), (lang, services)


@pytest.mark.parametrize("line,services,bad", [
    ("LinkedIn Outreach под ключ — от 900 €/мес", ["linkedin_outreach"], {900}),       # цена GEO
    ("LinkedIn Outreach под ключ — от 1 900 €/мес", ["linkedin_outreach"], {1900}),    # цена связки каналов
    ("LinkedIn Outreach под ключ\nот 900 €/мес", ["linkedin_outreach"], {900}),
    ("Бюджет: от 900 €/мес", ["linkedin_outreach"], {900}),
    ("Бюджет: от 1,000 €/мес", ["linkedin_outreach"], {1000}),
    ("Бюджет: 1200 долларов", ["linkedin_outreach"], {1200}),
    ("AI search optimisation (GEO) — from 1 200 €/month", ["ai_search"], {1200}),
    ("LinkedIn 1 200 €/мес, GEO 1 000 €/мес", ["linkedin_outreach", "ai_search"], {1000}),
    ("LinkedIn 1 200 €/мес, GEO 900 €/мес. Итого 2 100 €/мес", ["linkedin_outreach", "ai_search"], set()),
    ("LinkedIn Outreach — 1 200 €/мес\nSEO-аудит сайта — 350 € разово\nБюджет: 1 200 €/мес + 350 € разово",
     ["linkedin_outreach"], set()),                                                    # менеджер добавил услугу
    ("LinkedIn Outreach — 1 200 €/мес\nдополнительный профиль LinkedIn 400 €/мес\nИтого 1 600 €/мес",
     ["linkedin_outreach"], set()),
    ("LinkedIn и email — от 1 900 €/мес", ["linkedin_email"], set()),
    ("20 встреч в месяц, 300 контактов", ["linkedin_outreach"], set()),
])
def test_price_is_checked_with_its_service(line, services, bad):
    assert proposals.bad_prices(line, services) == bad


@pytest.mark.parametrize("goal,line", [
    ("Привлекать польские заводы через LinkedIn, старт в феврале, бюджет до 2500 евро в месяц.",
     "Цель: Привлекать польские заводы через LinkedIn, старт в феврале."),
    ("Бюджет до 2 500 €, нужны клиенты в Польше", "Цель: нужны клиенты в Польше."),
    ("бюджет до 2500 евро", None),
    ("встречи в Германии", "Цель: встречи в Германии."),
])
def test_client_budget_in_the_goal_does_not_block_sending(goal, line):
    _, body, *_ = proposals.render("ru", "Ольга", {}, ["linkedin_outreach"], goal)
    assert proposals.bad_prices(body, ["linkedin_outreach"]) == set()
    assert (line in body) if line else ("Цель" not in body)


def test_subject_does_not_use_a_russian_name_in_the_wrong_case():
    def subj(lang, facts):
        return proposals.render(lang, "Ольга", facts, ["seo_audit"], None)[0]
    assert subj("ru", {}) == "Предложение" and subj("ru", {"company": "Nordpump"}) == "Предложение для Nordpump"
    assert subj("en", {}) == "Proposal for Ольга"
