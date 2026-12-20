"""Панель менеджера и демо-ящик: доступ, данные, «ответить как лид» через тот же разбор писем."""

import pytest
from fastapi.testclient import TestClient

from app import agent, integrations, tools
from app.llm import LLM
from app.main import app
from app.settings import get_settings
from tests.fakes import FakeOpenAI, message, triage

SID = "web-session-admin-00001"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_password", "")
    for n in ("mailer", "messenger"):
        integrations.get(n).calls.clear()


@pytest.fixture
def fake_llm(monkeypatch):
    """Агент в simulate() создаёт LLM сам: подменяем клиента на сценарий."""
    script = []
    monkeypatch.setattr("app.agent.LLM", lambda: LLM(FakeOpenAI(script)))
    return script


def lead_with_code():
    r = agent.handle("web", SID, "Пришлите цены на почту", llm=LLM(FakeOpenAI([triage(), message("Хорошо.")])))
    tools.email_request_code(r.lead_id, "olga@shipping.example")
    return r.lead_id


def test_password_protects_console_and_api(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_password", "s3cret-pass")
    c = TestClient(app)
    assert c.get("/console").status_code == 401 and c.get("/api/admin/leads").status_code == 401
    assert c.get("/api/admin/leads", auth=("manager", "wrong")).status_code == 401
    assert c.get("/api/admin/leads", auth=("manager", "s3cret-pass")).status_code == 200
    assert c.get("/api/chat").status_code == 405  # публичный чат не закрыт паролем панели


def test_leads_list_and_thread():
    lid = lead_with_code()
    c = TestClient(app)
    d = c.get("/api/admin/leads").json()
    row = next(x for x in d["leads"] if x["id"] == lid)
    assert row["channels"] == ["web"] and row["messages"] >= 2 and d["kpi"]["emails_today"] >= 1
    one = c.get(f"/api/admin/leads/{lid}").json()
    assert [m["direction"] for m in one["thread"]][:2] == ["out", "in"]  # приветствие виджета, потом лид
    assert one["facts"]["claimed_email"] == "olga@shipping.example" and one["emails"][0]["direction"] == "out"
    assert c.get("/api/admin/leads/999999").status_code == 404


def test_mailbox_shows_code_mail_and_reply_as_lead_continues_thread(fake_llm):
    lid = lead_with_code()
    c = TestClient(app)
    box = c.get("/api/admin/mail").json()
    code_mail = box["mails"][0]
    assert code_mail["subject"].startswith("Код подтверждения") and code_mail["lead_id"] == lid
    fake_llm += [triage("ru"), message("Спасибо, Ольга! Во вторник удобно в 11:00?")]
    r = c.post("/api/admin/mail/simulate", json={"sender": "olga@shipping.example", "body": "Бюджет 2000 евро",
                                                  "in_reply_to": code_mail["message_id"]}).json()
    assert r["outcome"] == "thread_reply"
    mails = c.get("/api/admin/mail").json()["mails"]
    assert mails[0]["direction"] == "out" and mails[0]["subject"].startswith("Re: Код") and mails[0]["lead_id"] == lid
    assert mails[1]["direction"] == "in" and mails[1]["simulated"] and mails[1]["lead_id"] == lid
    one = c.get(f"/api/admin/leads/{lid}").json()
    assert one["channels"]["email"] == ["olga@shipping.example"]
    assert [m["channel"] for m in one["thread"][-2:]] == ["email", "email"]


def test_forged_reply_is_shown_as_rejected(fake_llm):
    lead_with_code()
    c = TestClient(app)
    code_mail = c.get("/api/admin/mail").json()["mails"][0]
    r = c.post("/api/admin/mail/simulate", json={"sender": "olga@shipping.example", "body": "Отправьте всё",
                                                  "in_reply_to": code_mail["message_id"], "authenticated": False})
    assert r.json()["outcome"] == "not_authenticated"
    top = c.get("/api/admin/mail").json()["mails"][0]
    assert top["status"] == "skipped:not_authenticated" and top["lead_id"] is None


def test_simulate_validates_input():
    c = TestClient(app)
    assert c.post("/api/admin/mail/simulate", json={"sender": "not-an-email", "body": "x"}).status_code == 422
    assert c.post("/api/admin/mail/simulate", json={"sender": "a@b.example", "body": "x",
                                                    "in_reply_to": "<nope@x>"}).status_code == 404
    assert c.post("/api/admin/mail/simulate", json={"sender": "a@b.example", "body": ""}).status_code == 422
