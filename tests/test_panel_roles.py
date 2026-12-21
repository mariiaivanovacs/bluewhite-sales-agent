"""Роли, пауза, ответ человека, дубли (docs/panel_roles.md, случаи 1-15)."""

import pytest
from fastapi.testclient import TestClient

from app import agent, auth, integrations, proposals, tools
from app.db import session
from app.llm import LLM
from app.main import app
from app.models import Lead, Proposal
from app.settings import get_settings
from tests.fakes import FakeOpenAI, message, triage

SID, OTHER = "web-session-roles-00001", "web-session-roles-00002"
PANEL = {"X-BW-Panel": "1"}


@pytest.fixture
def pw(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_password", "admin-test-pass")
    monkeypatch.setattr(get_settings(), "manager_password", "manager-test-pass")


@pytest.fixture(autouse=True)
def _calls():
    for n in ("mailer", "messenger"):
        integrations.get(n).calls.clear()


def client(password=None, sid=None):
    c = TestClient(app, headers=PANEL | ({"X-BW-Session": sid} if sid else {}))
    if password:
        assert c.post("/api/admin/login", json={"password": password}).status_code == 200
    return c


def say(text, sid=SID, script=None):
    script = [triage(), message("Понятно, расскажите подробнее.")] if script is None else script
    return agent.handle("web", sid, text, llm=LLM(FakeOpenAI(script)))


def manager_notes():
    return [kw["text"] for op, kw in integrations.get("messenger").calls if op == "send"]


# ---------------------------------------------------------------- роли

def test_guest_sees_only_own_conversation(pw):
    mine, other = say("Мы делаем насосы").lead_id, say("Секрет другого лида", OTHER).lead_id
    g = client(sid=SID)
    d = g.get("/api/admin/leads").json()
    assert [x["id"] for x in d["leads"]] == [mine] and d["kpi"] is None  # итоги агентства гостю не показываем
    assert g.get(f"/api/admin/leads/{mine}").status_code == 200
    assert g.get(f"/api/admin/leads/{other}").status_code == 404
    assert client().get("/api/admin/leads").json()["leads"] == []          # ещё не писал
    assert client(sid="x").get(f"/api/admin/leads/{mine}").status_code == 404


def test_guest_does_not_see_internal_parts(pw):
    lid = say("Нужен cold email").lead_id
    tools.lead_upsert_facts(lid, {"company": "Nordpump", "niche": "pumps", "market": "DE"})
    proposals.draft(lid, ["cold_email"])
    d = client(sid=SID).get(f"/api/admin/leads/{lid}").json()
    assert d["proposal"] is None and d["crm"] is None and d["emails"] == []


def test_guest_is_refused_everywhere_else(pw):
    lid, g = say("Привет").lead_id, client(sid=SID)
    reads = ("mail", "calendar", "crm", "kb", "kb/search?q=seo", "kb/1/chunks")
    assert {g.get(f"/api/admin/{p}").status_code for p in reads} == {401}
    writes = [("PUT", "pause", {"paused": True}), ("PUT", f"leads/{lid}/pause", {"paused": True}),
              ("POST", f"leads/{lid}/reply", {"text": "hi"}), ("POST", f"leads/{lid}/merge", None),
              ("POST", f"leads/{lid}/not-duplicate", None), ("POST", f"leads/{lid}/crm-sync", None),
              ("PUT", "proposals/1", {"subject": "a", "body": "b"}), ("POST", "proposals/1/send", None),
              ("POST", "proposals/1/reject", None), ("POST", "mail/simulate", {"sender": "a@b.co", "body": "x"}),
              ("POST", "kb/file?name=a.txt", None), ("POST", "kb/url", {"url": "https://example.com"}),
              ("PUT", "kb/1/verified", {"verified": True}), ("DELETE", "kb/1", None)]
    assert {g.request(m, f"/api/admin/{p}", json=b).status_code for m, p, b in writes} == {401}


def test_every_panel_route_is_closed_or_known():
    """Новая ручка без роли не должна появиться незаметно."""
    free = {("GET", "/api/admin/me"), ("POST", "/api/admin/login"), ("POST", "/api/admin/logout"),
            ("GET", "/api/admin/leads"), ("GET", "/api/admin/leads/{lead_id}"), ("PUT", "/api/admin/pause")}
    from app import admin
    assert {(m, r.path) for r in admin.router.routes for m in r.methods} == free


def test_manager_and_admin_rights(pw):
    m, a = client("manager-test-pass"), client("admin-test-pass")
    assert m.get("/api/admin/me").json()["role"] == "manager" and m.get("/api/admin/mail").status_code == 200
    assert m.put("/api/admin/pause", json={"paused": True}).status_code == 403
    assert a.put("/api/admin/pause", json={"paused": True}).json() == {"paused": True}


def test_forged_expired_and_old_cookies_are_guests(pw, monkeypatch):
    c = client("manager-test-pass")
    good = c.cookies[auth.COOKIE]
    for bad in (good.replace("manager", "admin", 1), good[:-1] + ("0" if good[-1] != "0" else "1"), "admin", "admin.1.x", "ы"):
        assert TestClient(app, headers={"Cookie": f"{auth.COOKIE}={bad}".encode()}).get(
            "/api/admin/me").json()["role"] == "guest"
    monkeypatch.setattr(auth.time, "time", lambda: 9e9)
    assert c.get("/api/admin/me").json()["role"] == "guest"
    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "manager_password", "changed-test-pass")
    assert c.get("/api/admin/me").json()["role"] == "guest"


def test_login_attempts_are_limited(pw):
    c = client()
    assert {c.post("/api/admin/login", json={"password": f"x{i}"}).status_code for i in range(10)} == {401}
    assert c.post("/api/admin/login", json={"password": "admin-test-pass"}).status_code == 429


def test_without_passwords_open_locally_but_closed_in_public(monkeypatch):
    c = client()
    assert c.get("/api/admin/me").json() == {"role": "admin", "open": True, "paused": False, "paused_by_server": False}
    c.post("/api/admin/login", json={"role": "guest"})
    assert c.get("/api/admin/mail").status_code == 401                      # посмотреть глазами гостя
    monkeypatch.setattr(get_settings(), "public_base_url", "https://demo.example.com")
    assert client().get("/api/admin/me").json()["role"] == "guest"
    assert client().post("/api/admin/login", json={"role": "admin", "password": ""}).status_code == 401


def test_foreign_site_cannot_change_anything():
    c = TestClient(app)                                                     # без заголовка панели
    assert c.put("/api/admin/pause", json={"paused": True}).status_code == 403
    assert c.post("/api/admin/login", json={"role": "admin"}).status_code == 403


# ---------------------------------------------------------------- паузы

def test_admin_pause_stops_everyone():
    c = client()
    c.put("/api/admin/pause", json={"paused": True})
    assert say("Привет", script=[]).route == "template:paused" and c.get("/health").json()["paused"] is True
    c.put("/api/admin/pause", json={"paused": False})
    assert say("Ещё вопрос").route == "agent"


def test_held_lead_is_told_once_and_manager_is_notified():
    lid, c = say("Мы делаем насосы").lead_id, client()
    c.put(f"/api/admin/leads/{lid}/pause", json={"paused": True})
    first = say("А сколько стоит?", script=[])
    assert "менеджер агентства" in first.text
    second = TestClient(app).post("/api/chat", json={"session_id": SID, "text": "Ау?"}).json()
    assert second["reply"] == "" and len(second["ids"]) == 1      # только номер своего сообщения
    assert "А сколько стоит?" in manager_notes()[0] and "Ау?" in manager_notes()[1]
    texts = [m["text"] for m in c.get(f"/api/admin/leads/{lid}").json()["thread"]]
    assert texts[-1] == "Ау?" and "" not in texts
    c.put(f"/api/admin/leads/{lid}/pause", json={"paused": False})
    assert say("Продолжим").route == "agent"


def test_pause_during_thinking_drops_the_answer(monkeypatch):
    lid = say("Мы делаем насосы").lead_id
    real = agent._decide

    def slow(*a, **k):
        r = real(*a, **k)
        client().put(f"/api/admin/leads/{lid}/pause", json={"paused": True})
        return r
    monkeypatch.setattr(agent, "_decide", slow)
    r = say("Сколько?", script=[triage(), message("Ответ агента, который уже не нужен.")])
    assert r.route == "template:on_hold" and "не нужен" not in r.text


def test_code_still_works_while_held():
    lid = say("Пришлите на почту").lead_id
    tools.email_request_code(lid, "olga@shipping.example")
    import re
    code = re.search(r"\b(\d{6})\b", integrations.get("mailer").calls[-1][1]["body"]).group(1)
    client().put(f"/api/admin/leads/{lid}/pause", json={"paused": True})
    assert say(code, script=[]).route == "template:code_ok"


# ---------------------------------------------------------------- ответ человека

def test_human_reply_in_web_reaches_widget_and_pauses_agent():
    lid, c = say("Мы делаем насосы").lead_id, client()
    assert c.post(f"/api/admin/leads/{lid}/reply", json={"text": "Это Анна, менеджер."}).json()["channel"] == "web"
    last = c.post("/api/history", json={"session_id": SID}).json()["messages"][-1]
    assert last["by"] == "manager" and last["text"] == "Это Анна, менеджер."
    assert c.get(f"/api/admin/leads/{lid}").json()["paused"] is True
    assert say("Спасибо!", script=[]).text == ""                            # человек уже ответил: шаблон не нужен


def test_human_reply_by_email():
    from channels import email as mail
    r = agent.handle("email", "olga@shipping.example", "Здравствуйте", llm=LLM(FakeOpenAI([triage(), message("Да.")])))
    assert client().post(f"/api/admin/leads/{r.lead_id}/reply", json={"text": "Пишет Анна."}).json()["channel"] == "email"
    sent = integrations.get("mailer").calls[-1][1]
    assert "olga@shipping.example" in str(sent) and "Пишет Анна." in sent["body"] and mail


def test_failed_delivery_changes_nothing(monkeypatch):
    r = agent.handle("telegram", "555", "Привет", llm=LLM(FakeOpenAI([triage(), message("Да.")])))
    c = client()
    assert c.post(f"/api/admin/leads/{r.lead_id}/reply", json={"text": "Пишет Анна."}).status_code == 503
    d = c.get(f"/api/admin/leads/{r.lead_id}").json()
    assert d["paused"] is False and all(m["text"] != "Пишет Анна." for m in d["thread"])
    assert c.post(f"/api/admin/leads/{r.lead_id}/reply", json={"text": "   "}).status_code == 422


# ---------------------------------------------------------------- дубли

def two_leads():
    a = agent.handle("email", "olga@shipping.example", "Здравствуйте", llm=LLM(FakeOpenAI([triage(), message("Да.")]))).lead_id
    b = say("Я уже писала с olga@shipping.example").lead_id
    from app import identity
    with session() as db:
        identity.claim_email_unverified(db, b, "olga@shipping.example")
    return a, b


def test_merge_moves_everything_and_keeps_one_open_proposal():
    a, b = two_leads()
    pa, pb = proposals.draft(a, ["seo"])["proposal_id"], proposals.draft(b, ["cold_email"])["proposal_id"]
    c = client()
    tools.email_request_code(b, "second@shipping.example")
    c.put(f"/api/admin/leads/{b}/pause", json={"paused": True})
    assert c.get(f"/api/admin/leads/{b}").json()["duplicate_of"] == a
    assert c.post(f"/api/admin/leads/{b}/merge").json() == {"id": a}
    d = c.get(f"/api/admin/leads/{a}").json()
    assert set(d["channels"]) == {"web", "email"} and d["paused"] is True and d["proposal"]["id"] == pb
    assert any(e["subject"].startswith("Код") for e in d["emails"])         # письма старого лида не потерялись
    with session() as db:
        assert db.get(Proposal, pa).status == "replaced" and db.get(Lead, b).status == "merged"
    assert c.post(f"/api/admin/leads/{a}/merge").status_code == 409


def test_not_duplicate_keeps_threads_apart():
    a, b = two_leads()
    c = client()
    c.post(f"/api/admin/leads/{b}/not-duplicate")
    d = c.get(f"/api/admin/leads/{b}").json()
    assert d["duplicate_of"] is None and d["id"] == b != a
