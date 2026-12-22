"""Обход лимитов и доступ во внутреннюю сеть: каждая проверка повторяет настоящую попытку."""

import http.server
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import agent, auth, identity, integrations, kb_docs, ratelimit, tools
from app.db import session
from app.llm import LLM
from app.main import app
from app.models import Lead, Message, Trace
from app.settings import get_settings
from tests.fakes import FakeOpenAI, message, triage


def count(model, *where):
    with session() as db:
        return db.scalar(select(func.count()).select_from(model).where(*where))


# ---------------------------------------------------------------- адрес посетителя

@pytest.mark.parametrize("host,forwarded,want", [
    ("172.18.0.1", "9.9.9.9, 203.0.113.7", "203.0.113.7"),   # левое значение прислал сам посетитель
    ("172.18.0.1", "203.0.113.7", "203.0.113.7"), ("127.0.0.1", "2001:db8::1", "2001:db8::1"),
    ("172.18.0.1", None, "172.18.0.1"), ("172.18.0.1", "что угодно", "172.18.0.1"),
    ("172.99.0.1", "203.0.113.7", "172.99.0.1"),             # чужой публичный адрес, а не наш прокси
    ("198.51.100.4", "203.0.113.7", "198.51.100.4"), ("testclient", "203.0.113.7", "testclient"),
])
def test_visitor_address_cannot_be_forged(host, forwarded, want):
    req = SimpleNamespace(client=SimpleNamespace(host=host), headers={"x-forwarded-for": forwarded} if forwarded else {})
    assert auth.client_ip(req) == want


# ---------------------------------------------------------------- лимиты под одновременными запросами

def test_limit_is_exact_under_parallel_requests():
    with ThreadPoolExecutor(16) as p:
        assert sum(p.map(lambda _: ratelimit.hit("k", 5, timedelta(hours=1)), range(40))) == 5


@pytest.fixture
def passwords(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_password", "admin-test-pass")
    monkeypatch.setattr(get_settings(), "manager_password", "manager-test-pass")


def login(password):
    return TestClient(app, headers={"X-BW-Panel": "1"}).post("/api/admin/login", json={"password": password}).status_code


def test_login_limit_is_exact_under_parallel_requests(passwords):
    with ThreadPoolExecutor(16) as p:
        codes = list(p.map(lambda i: login(f"x{i}"), range(40)))
    assert codes.count(401) == 10 and codes.count(429) == 30
    assert login("admin-test-pass") == 429


def test_right_password_does_not_use_up_attempts(passwords):
    assert [login("manager-test-pass") for _ in range(12)] == [200] * 12
    assert [login("x") for _ in range(11)] == [401] * 10 + [429]


# ---------------------------------------------------------------- письма с кодом на один адрес

def test_one_address_gets_at_most_five_codes_an_hour_from_all_conversations():
    integrations.get("mailer").calls.clear()
    denied = 0
    for i in range(12):
        with session() as db:
            lid = identity.resolve_lead(db, "web", f"bomb-session-{i:010d}").id
        try:
            tools.email_request_code(lid, "Victim@example.com" if i % 2 else "victim@example.com")
        except tools.ToolDenied as e:
            denied += "this address" in str(e)
    assert len(integrations.get("mailer").calls) == 5 and denied == 7


# ---------------------------------------------------------------- поток сообщений не заполняет базу

def say(sid, text="Нужен SEO-аудит", ip="203.0.113.9"):
    return agent.handle("web", sid, text, ip=ip, llm=LLM(FakeOpenAI([triage(), message("Какой у вас сайт?")])))


def test_flood_from_one_address_creates_no_leads_over_the_limit(monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_per_ip_hour", 3)
    routes = [say(f"flood-session-{i:010d}", "x " * 500).route for i in range(12)]
    assert routes[3:] == ["template:rate_limited"] * 9 and count(Lead) == 3
    assert count(Trace, Trace.lead_id.is_(None)) == 0


def test_known_client_over_the_limit_keeps_words_in_the_thread(monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_per_ip_hour", 1)
    monkeypatch.setattr(agent, "KEEP_OVER_LIMIT", 2)
    lid = say("known-session-0000001").lead_id
    got = [say("known-session-0000001", f"Ещё вопрос {i}") for i in range(4)]
    assert all(r.route == "template:rate_limited" and r.text and r.lead_id == lid for r in got)
    with session() as db:
        said = [m.text for m in db.scalars(select(Message).where(Message.direction == "in").order_by(Message.id))]
    assert said == ["Нужен SEO-аудит", "Ещё вопрос 0", "Ещё вопрос 1"]


def test_empty_message_creates_no_lead():
    r = say("empty-session-0000001", "   ")
    assert r.route == "template:empty" and r.text and count(Lead) == 0


def test_code_from_the_letter_works_over_the_limit(monkeypatch):
    lid = say("codes-session-0000001").lead_id
    integrations.get("mailer").calls.clear()
    tools.email_request_code(lid, "anna@pumps.example")
    code = integrations.get("mailer").calls[-1][1]["body"].split("\n")[0].split()[-1]
    monkeypatch.setattr(get_settings(), "rate_limit_per_ip_hour", 0)
    assert say("codes-session-0000001", code).route == "template:code_ok_email"


# ---------------------------------------------------------------- внутренняя сеть сервера

@pytest.fixture
def inner(monkeypatch):
    """Внутренний сервис и имя, которое сначала ведёт на публичный адрес, а при соединении на него."""
    asked = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<title>INTERNAL SECRET</title>")

        def log_message(self, *a): ...
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    real, seen = socket.getaddrinfo, []

    def fake(host, *a, **k):
        if host in ("rebind.example", b"rebind.example"):
            seen.append(1)
            return real("93.184.216.34" if len(seen) == 1 else "127.0.0.1", *a, **k)
        return real(host, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    yield SimpleNamespace(port=srv.server_port, asked=asked)
    srv.shutdown()


def test_company_lookup_never_reaches_the_inner_network(inner):
    lid = say("lookup-session-000001").lead_id
    for host in ("rebind.example", "127.0.0.1", "[::1]", "[::ffff:127.0.0.1]", "localhost"):
        with pytest.raises(tools.ToolDenied, match="only public"):
            tools.company_lookup_public(lid, f"http://{host}:{inner.port}/")
    assert inner.asked == []


def test_document_link_never_reaches_the_inner_network(inner):
    with pytest.raises(kb_docs.KbDenied, match="Only public"):
        kb_docs.fetch(f"http://rebind.example:{inner.port}/")
    assert inner.asked == []


# ---------------------------------------------------------------- номер разговора не попадает в адрес

def test_history_does_not_take_the_conversation_number_from_the_url():
    c = TestClient(app)
    assert c.get("/api/history", params={"session_id": "hist-session-0000001"}).status_code == 405
    assert c.post("/api/history", json={"session_id": "bad id"}).status_code == 422
