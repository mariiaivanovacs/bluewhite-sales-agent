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
    assert note["chat_id"] == "manager" and ("Отправить", f"prop:send:{out['proposal_id']}") in note["buttons"]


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
    assert "console" in bot.sent[-1]["text"] and sent_mail() == []
    cq["data"] = f"prop:send:{pid}"
    telegram.handle_update(bot, {"update_id": 7, "callback_query": cq})
    assert len(sent_mail()) == 1 and "Отправлено" in bot.sent[-1]["text"]


def test_case12_rejected_sends_nothing_and_agent_knows():
    lid = lead()
    pid = proposals.draft(lid, ["website"])["proposal_id"]
    assert proposals.status_for_agent(lid).startswith("drafted")
    proposals.reject(pid, "panel")
    assert sent_mail() == [] and "manager" in proposals.status_for_agent(lid)
    with pytest.raises(proposals.ProposalDenied):
        proposals.send(pid, "panel")


def test_price_detection():
    assert proposals.prices_in("от 1 200 €/мес и 350 € разово, 1900 EUR") == {1200, 350, 1900}
    assert proposals.bad_prices("Итого 1 550 € разово", ["website", "seo_audit"]) == {1550}
    assert proposals.bad_prices("Итого 900 €", ["website", "seo_audit"]) == set()   # сумма выбранных услуг


def test_admin_panel_edit_send_flow():
    from app.main import app
    c = TestClient(app)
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
    msgs = TestClient(app).get("/api/history", params={"session_id": "sess-prop-widget-000001"}).json()["messages"]
    assert "Отправили предложение" in msgs[-1]["text"] and not any("Здравствуйте" in m["text"] for m in msgs)
