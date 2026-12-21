"""Экран CRM: возможные дубли, сумма без двойного счёта, итог прошедшего звонка."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import crm, deals, identity, integrations, tools
from app.db import session
from app.main import app
from app.models import Lead
from tests.test_meetings import lead

SID = "sess-deals-{:010d}"


def card(i, company=None, marked=None, apart=""):
    return {"id": i, "facts": {"company": company, deals.APART_KEY: apart}, "marked": marked}


@pytest.mark.parametrize("a,b,one", [
    ("SIA Nordpump", "nordpump", True), ("Nordpump Ltd.", "NORDPUMP", True), ("Nordpump", "Nordpump Service", False),
    ("", "", False), (None, None, False), ("SIA", "SIA", True), ("SIA", "Ltd", False)])
def test_company_names(a, b, one):
    assert deals.same(card(1, a), card(2, b)) is one


def test_mark_and_manager_decision():
    assert deals.same(card(1, "A", marked=2), card(2, "B")) and deals.same(card(1, "A"), card(2, "B", marked=1))
    assert not deals.same(card(1, "A", apart="2"), card(2, "A")) and not deals.same(card(1, "A"), card(2, "A", apart="7,1"))
    assert not deals.same(card(1, "A"), card(1, "A"))


def test_group_is_counted_once_even_through_a_chain():
    dups = deals.duplicates([card(1, "A"), card(2, "A", marked=3), card(3, "B"), card(4, "C"), card(5)])
    assert dups == {1: [2], 2: [1, 3], 3: [2], 4: [], 5: []}
    assert deals.counted_once({1: 100, 2: 0, 3: 300, 4: 50, 5: 0}, dups) == {3, 4, 5}
    assert deals.counted_once({1: 100, 2: 100}, {1: [2], 2: [1]}) == {1}
    assert deals.counted_once({1: 100, 3: 300}, dups) == {1, 3}   # 2 не в сумме, связи между 1 и 3 нет


@pytest.fixture
def panel():
    return TestClient(app, headers={"X-BW-Panel": "1"})


def board(panel):
    d = panel.get("/api/admin/crm").json()
    return d, {x["lead_id"]: x | {"col": c["key"]} for c in d["columns"] for x in c["deals"]}


def test_pipeline_sum_and_not_duplicate(panel):
    before = board(panel)[0]["pipeline_eur_month"]
    a, b = (lead(ext=SID.format(n), company=c, score=80, budget_eur_month=m)
            for n, c, m in ((1, "SIA Dupla", 2000), (2, "Dupla", 1500)))
    crm.sync_lead(a), crm.sync_lead(b)
    d, rows = board(panel)
    assert rows[a]["duplicates"] == [b] and rows[b]["duplicates"] == [a]
    assert (rows[a]["counted"], rows[b]["counted"]) == (True, False) and d["pipeline_eur_month"] == before + 2000
    assert panel.post(f"/api/admin/leads/{b}/not-duplicate", json={"other": a}).status_code == 200
    d, rows = board(panel)
    assert rows[a]["duplicates"] == [] and d["pipeline_eur_month"] == before + 3500


def test_merge_only_for_similar_leads(panel):
    a, b, c = (lead(ext=SID.format(n), company=x, score=80) for n, x in ((11, "Mergo"), (12, "Mergo"), (13, "Else")))
    assert panel.post(f"/api/admin/leads/{c}/merge", json={"other": a}).status_code == 409
    assert panel.post(f"/api/admin/leads/{b}/merge", json={"other": b}).status_code == 409
    assert panel.post(f"/api/admin/leads/{b}/merge", json={"other": 10**8}).status_code == 404
    with session() as db:
        assert db.get(Lead, b).status == "active"      # само ничего не склеилось
    assert panel.post(f"/api/admin/leads/{b}/merge", json={"other": a}).json() == {"id": a}


def met(n, hours, **f):
    at = (datetime.now(UTC) + timedelta(hours=hours)).isoformat()
    return lead(ext=SID.format(n), company=f"Call{n}", score=80, budget_eur_month=1000, meeting_at=at, stage="booked", **f)


def test_call_result_moves_the_deal(panel):
    lid = met(21, -2)
    crm.sync_lead(lid)
    before = board(panel)[0]["pipeline_eur_month"]
    assert board(panel)[1][lid]["col"] == "appointmentscheduled" and board(panel)[1][lid]["call_result"] is None
    url = f"/api/admin/leads/{lid}/call-result"
    assert panel.put(url, json={"result": "maybe"}).status_code == 422
    assert panel.put(url, json={"result": "interested", "note": "Ждут договор"}).status_code == 200
    crm.sync_lead(lid)
    sent = integrations.get("crm").calls[-1][1]["payload"]
    assert sent["deal"]["dealstage"] == "qualifiedtobuy" and "Call held" in sent["note"] and "Ждут договор" in sent["note"]
    assert crm.sync_lead(lid) == {"status": "unchanged"}
    assert panel.put(url, json={"result": "lost"}).status_code == 200    # передумали: итог можно сменить
    crm.sync_lead(lid)
    d, rows = board(panel)
    assert rows[lid]["col"] == "closedlost" and d["pipeline_eur_month"] == before - 1000


def test_no_result_before_the_call_or_without_it(panel):
    for lid in (met(22, 5), lead(ext=SID.format(23), score=80)):
        assert panel.put(f"/api/admin/leads/{lid}/call-result", json={"result": "won"}).status_code == 409


def test_result_belongs_to_one_call(panel):
    lid = met(24, -3)
    panel.put(f"/api/admin/leads/{lid}/call-result", json={"result": "no_show"})
    assert deals.call_result(tools.facts_of(lid))["key"] == "no_show"
    with session() as db:
        identity.set_fact(db, lid, "meeting_at", (datetime.now(UTC) + timedelta(days=1)).isoformat())
    assert deals.call_result(tools.facts_of(lid)) is None
    assert deals.call_result({"meeting_at": "x", deals.RESULT_KEY: "not json"}) is None


def test_guest_and_model_do_not_see_the_result(panel, monkeypatch):
    from app.settings import get_settings
    lid = met(25, -3)
    panel.put(f"/api/admin/leads/{lid}/call-result", json={"result": "lost", "note": "секрет"})
    assert panel.get(f"/api/admin/leads/{lid}").json()["call_result"]["note"] == "секрет"
    assert "секрет" not in str(tools.lead_get(lid))
    monkeypatch.setattr(get_settings(), "admin_password", "admin-test-pass")
    monkeypatch.setattr(get_settings(), "manager_password", "manager-test-pass")
    g = TestClient(app, headers={"X-BW-Panel": "1", "X-BW-Session": SID.format(25)})
    r = g.get(f"/api/admin/leads/{lid}")
    assert r.status_code == 200 and "секрет" not in r.text and r.json()["call_result"] is None
    assert g.put(f"/api/admin/leads/{lid}/call-result", json={"result": "won"}).status_code == 401
