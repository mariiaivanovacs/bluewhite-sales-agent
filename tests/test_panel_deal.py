"""Правая панель: правка данных лида и новое предложение из панели."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import identity, integrations, tools
from app.db import session
from app.main import app
from app.models import Trace
from app.settings import get_settings


@pytest.fixture
def c():
    integrations.get("messenger").calls.clear()
    return TestClient(app, headers={"X-BW-Panel": "1"})


def lead(**facts):
    with session() as db:
        lid = identity.resolve_lead(db, "web", "web-session-deal-000001").id
        identity.add_message(db, lid, "web", "in", "привет")
    if facts:
        tools.lead_upsert_facts(lid, facts)
    return lid


def save(c, lid, **facts):
    return c.put(f"/api/admin/leads/{lid}/facts", json={"facts": facts})


def test_manager_edit_rescores_and_agent_does_not_overwrite(c):
    lid = lead(company="Nord", budget_eur_month=500)
    before = c.get(f"/api/admin/leads/{lid}").json()["score"]
    assert save(c, lid, budget_eur_month="2 000 €", name="Анна").json()["changed"] == ["budget_eur_month", "name"]
    d = c.get(f"/api/admin/leads/{lid}").json()
    assert d["facts"]["budget_eur_month"] == "2000" and d["name"] == "Анна" and d["score"] == before + 20
    tools.lead_upsert_facts(lid, {"budget_eur_month": 100, "name": "Бот", "company": "Nord Pump"})
    d = c.get(f"/api/admin/leads/{lid}").json()
    assert (d["facts"]["budget_eur_month"], d["name"], d["facts"]["company"]) == ("2000", "Анна", "Nord Pump")


def test_empty_value_clears_field_and_log_keeps_before_and_after(c):
    lid = lead(company="Nord")
    save(c, lid, company="")
    assert "company" not in c.get(f"/api/admin/leads/{lid}").json()["facts"]
    with session() as db:
        t = db.scalar(select(Trace).where(Trace.kind == "audit", Trace.name == "facts"))
        assert t.data == {"before": {"company": "Nord"}, "after": {"company": None}}


@pytest.mark.parametrize("bad", [{"budget_eur_month": "много"}, {"budget_eur_month": "nan"}, {"budget_eur_month": "-5"},
                                 {"website": "javascript:alert(1)"}, {"is_b2b": "maybe"}, {"score": "100"},
                                 {"claimed_email": "a@b.lv"}])
def test_bad_or_protected_values_are_refused(c, bad):
    lid = lead(company="Nord")
    assert save(c, lid, **bad).status_code == 422
    assert c.get(f"/api/admin/leads/{lid}").json()["facts"]["company"] == "Nord"


def test_new_proposal_from_panel_is_a_silent_draft(c):
    lid = lead(company="Nord")
    assert {s["key"] for s in c.get("/api/admin/services").json()} >= {"cold_email", "seo"}
    assert c.post(f"/api/admin/leads/{lid}/proposal", json={"services": ["cold_email"]}).status_code == 200
    p = c.get(f"/api/admin/leads/{lid}").json()["proposal"]
    assert p["status"] == "pending" and not p["can_send"] and p["monthly_eur"] == 1200
    assert integrations.get("messenger").calls == []
    assert c.post(f"/api/admin/leads/{lid}/proposal", json={"services": ["nope"]}).status_code == 409
    assert c.post(f"/api/admin/leads/{lid}/proposal", json={"services": []}).status_code == 422
    assert c.post("/api/admin/leads/99999/proposal", json={"services": ["seo"]}).status_code == 404


def test_guest_cannot_edit_or_draft(c, monkeypatch):
    lid = lead()
    monkeypatch.setattr(get_settings(), "admin_password", "admin-test-pass")
    assert save(c, lid, company="X").status_code == 401
    assert c.post(f"/api/admin/leads/{lid}/proposal", json={"services": ["seo"]}).status_code == 401
    assert c.get("/api/admin/services").status_code == 401
