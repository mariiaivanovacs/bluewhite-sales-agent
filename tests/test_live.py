"""Живые обновления и журнал действий (docs/live.md)."""

import contextlib
import json
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from starlette.websockets import WebSocketDisconnect

from app import identity
from app.db import engine, session
from app.main import app
from app.models import Trace
from app.settings import get_settings

SID, OTHER = "web-session-live-000001", "web-session-live-000002"
PANEL = {"X-BW-Panel": "1"}
ORIGIN = {"origin": "http://testserver"}


@pytest.fixture
def pw(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_password", "admin-test-pass")
    monkeypatch.setattr(get_settings(), "manager_password", "manager-test-pass")


@pytest.fixture
def web():
    with TestClient(app, headers=PANEL) as c:  # with: запускает слушателя базы
        yield c


def lead(sid, text="привет"):
    with session() as db:
        lid = identity.resolve_lead(db, "web", sid).id
        identity.add_message(db, lid, "web", "in", text)
    return lid


def write(lid, text="новое"):
    with session() as db:
        identity.add_message(db, lid, "telegram", "in", text)


def recv(ws, timeout=5):
    """receive_json без вечного ожидания: None, если сигнала нет."""
    box = []

    def read():
        with contextlib.suppress(Exception):  # сокет закрыли, пока ждали: сигнала не было
            box.append(ws.receive_text())
    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(timeout)
    return json.loads(box[0]) if box else None


def ready(ws, sid=None):
    ws.send_text(json.dumps({"sid": sid}))
    return recv(ws)


def test_manager_gets_signal_when_another_process_writes(pw, web):
    lid = lead(SID)
    web.post("/api/admin/login", json={"password": "manager-test-pass"})
    with web.websocket_connect("/api/admin/live", headers=ORIGIN) as ws:
        assert "ready" in ready(ws)["about"]
        write(lid)
        got = recv(ws)
        assert lid in got["leads"] and "новое" not in json.dumps(got, ensure_ascii=False)


def test_guest_gets_signals_only_about_own_lead(pw, web):
    mine, other = lead(SID), lead(OTHER)
    with web.websocket_connect("/api/admin/live", headers=ORIGIN) as ws:
        ready(ws, SID)
        write(other)
        write(mine)
        assert recv(ws)["leads"] == [mine]


def test_widget_gets_signal_without_lead_number_and_not_for_others(web):
    mine, other = lead(SID), lead(OTHER)
    with web.websocket_connect("/api/live") as ws:
        assert ready(ws, SID) == {"changed": True}
        write(mine)
        assert recv(ws) == {"changed": True}
        write(other)
        assert recv(ws, 1) is None
        write(mine)  # чтобы поток чтения не завис


def test_panel_socket_refuses_foreign_site(web):
    with pytest.raises(WebSocketDisconnect) as e, \
            web.websocket_connect("/api/admin/live", headers={"origin": "https://evil.example"}):
        pass
    assert e.value.code == 1008


def audit():
    with session() as db:
        return [(t.name, t.status, t.lead_id, t.data["role"]) for t in
                db.scalars(select(Trace).where(Trace.kind == "audit").order_by(Trace.id))]


def test_actions_and_refusals_are_logged(pw):
    lid = lead(SID)
    c = TestClient(app, headers=PANEL)
    assert c.put(f"/api/admin/leads/{lid}/pause", json={"paused": True}).status_code == 401
    c.post("/api/admin/login", json={"password": "manager-test-pass"})
    assert c.put(f"/api/admin/leads/{lid}/pause", json={"paused": True}).status_code == 200
    c.get("/api/admin/leads")
    assert audit() == [("PUT /leads/{lead_id}/pause", "error", lid, "guest"),
                       ("PUT /leads/{lead_id}/pause", "ok", lid, "manager")]


def queries(fn):
    n = []

    def count(*_):
        n.append(1)
    event.listen(engine(), "before_cursor_execute", count)
    fn()
    event.remove(engine(), "before_cursor_execute", count)
    return len(n)


def test_query_count_does_not_grow_with_leads():
    c = TestClient(app, headers=PANEL)
    for path in ("leads", "crm"):
        lead(f"web-session-count-{path}-000")
        few = queries(lambda p=path: c.get(f"/api/admin/{p}"))
        for i in range(1, 8):
            lead(f"web-session-count-{path}-{i:03}")
        many = queries(lambda p=path: c.get(f"/api/admin/{p}"))
        assert many == few and many < 15, (path, few, many)
