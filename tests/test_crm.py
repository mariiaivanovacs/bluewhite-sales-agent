"""Слайс 7: HubSpot через n8n. Случаи из docs/hubspot.md; номера в именах = номера случаев."""

import base64
import json

import pytest
from fastapi.testclient import TestClient

from app import crm, identity, integrations
from app.db import session
from app.integrations import n8n_crm
from app.main import app
from app.settings import get_settings
from tests.fakes import calls, fcall, message, triage
from tests.test_agent import HOT_FACTS, facts, run


@pytest.fixture(autouse=True)
def _crm(monkeypatch):
    c = integrations.get("crm")
    c.calls.clear()
    c.contacts.clear()
    c.deals.clear()
    c.notes.clear()
    c.fail_next = 0
    monkeypatch.setattr(crm, "RETRY_DELAYS", (0, 0, 0))
    integrations.get("messenger").calls.clear()
    return c


def lead(ext="sess-crm-000000000001", **f):
    with session() as db:
        lid = identity.resolve_lead(db, "web", ext).id
        for k, v in f.items():
            identity.set_fact(db, lid, k, str(v))
    return lid


def test_case1_noise_and_low_score_are_not_sent(_crm):
    assert crm.sync_lead(lead(lead_type="vendor_spam", score=90))["status"] == "skipped"
    assert crm.sync_lead(lead("sess-crm-low-00000001", score=20))["status"] == "skipped"
    assert not _crm.calls


def test_hot_turn_creates_contact_deal_and_note(_crm):
    r, _ = run("Мы делаем теплообменники, я владелец, Германия, бюджет 2000 € в месяц.", [
        triage("ru"), calls(fcall("lead_upsert_facts", {"facts": HOT_FACTS})),
        message("Подходит LinkedIn + Email от 1 900 € в месяц. Обсудим на бесплатной встрече во вторник?")])
    p = _crm.calls[-1][1]["payload"]
    assert p["deal"]["dealname"].startswith(f"BW #{r.lead_id} · Wärmetechnik")
    assert p["deal"]["dealstage"] == "qualifiedtobuy" and p["deal"]["hs_priority"] == "high"  # звонок ещё не назначен
    assert p["deal"]["amount"] == "2000" and "Score:" in p["deal"]["description"]
    assert "email" not in p["contact"] and p["note"].startswith("Agent stage: book")
    f = facts(r.lead_id)
    assert f["crm_status"] == "ok" and f["crm_deal_id"].startswith("mock-deal-")
    # сама переписка в CRM не уходит
    assert "теплообменники" not in json.dumps(p, ensure_ascii=False)


def test_case3_unverified_email_is_not_sent(_crm):
    lid = lead(score=80, claimed_email="someone@else.example")
    crm.sync_lead(lid)
    assert "email" not in _crm.calls[-1][1]["payload"]["contact"]


def test_case4_5_7_8_no_duplicates_no_resend_notes_only_on_change(_crm):
    lid = lead(score=80, company="Pumps", stage="qualify")
    first = crm.sync_lead(lid)
    assert crm.sync_lead(lid) == {"status": "unchanged"}                    # 7
    with session() as db:
        identity.set_fact(db, lid, "budget_eur_month", "2500")
    crm.sync_lead(lid)
    p = _crm.calls[-1][1]["payload"]
    assert p["deal_id"] == first["deal_id"] and p["contact_id"]             # 5: по сохранённым id
    assert p["note"] is None                                                # 8: этап не менялся
    assert len(_crm.deals) == 1 and len(_crm.notes) == 1
    with session() as db:
        identity.set_fact(db, lid, "stage", "book")
    crm.sync_lead(lid)
    assert len(_crm.notes) == 2 and len(_crm.deals) == 1


def test_case9_retries_then_fails_visibly_and_notifies_once(_crm):
    lid = lead(score=80)
    _crm.fail_next = 2
    assert crm.sync_lead(lid)["status"] == "ok"            # третья попытка прошла
    _crm.fail_next = 99
    with session() as db:
        identity.set_fact(db, lid, "budget_eur_month", "3000")
    assert crm.sync_lead(lid)["status"] == "failed"
    with session() as db:
        identity.set_fact(db, lid, "budget_eur_month", "3100")
    crm.sync_lead(lid)
    f = facts(lid)
    assert f["crm_status"] == "failed" and "mock CRM is down" in f["crm_error"]
    notes = [c for c in integrations.get("messenger").calls if "HubSpot" in c[1]["text"]]
    assert len(notes) == 1
    _crm.fail_next = 0
    c = TestClient(app, headers={"X-BW-Panel": "1"})
    assert c.post(f"/api/admin/leads/{lid}/crm-sync").json()["status"] == "ok"   # кнопка «Повторить»
    assert c.get(f"/api/admin/leads/{lid}").json()["crm"]["status"] == "ok"
    assert c.post("/api/admin/leads/999999/crm-sync").status_code == 404


def test_crm_failure_never_breaks_the_reply(_crm, monkeypatch):
    def boom(_):
        raise RuntimeError("crm exploded")
    monkeypatch.setattr(crm, "sync_lead", boom)
    r, _ = run("Сколько стоит?", [triage("ru"), message("От 1 200 € в месяц. Чем занимаетесь?")])
    assert r.route == "agent" and r.text.startswith("От 1 200")


def test_case10_signature_is_over_exact_payload_bytes():
    body, headers = n8n_crm.envelope("s3cret", {"lead_id": 1, "contact": {"company": "Wärme"}}, now=1700000000)
    assert headers["X-BW-Signature"] == n8n_crm.sign("s3cret", "1700000000", body["payload_b64"])
    assert n8n_crm.sign("other", "1700000000", body["payload_b64"]) != headers["X-BW-Signature"]
    assert json.loads(base64.b64decode(body["payload_b64"]))["contact"]["company"] == "Wärme"


def test_n8n_client_refuses_without_secret(monkeypatch):
    st = get_settings().model_copy(update={"n8n_webhook_secret": ""})
    with pytest.raises(RuntimeError, match="unsigned"):
        n8n_crm.N8nCRM(st)


def test_deal_url_only_with_portal_and_real_ids(monkeypatch):
    monkeypatch.setattr(get_settings(), "hubspot_portal_id", "1234567")
    assert crm.deal_url("987") == "https://app.hubspot.com/contacts/1234567/record/0-3/987"
    assert crm.deal_url("mock-deal-1") is None and crm.deal_url(None) is None


def test_case14_deleted_in_hubspot_is_recreated_once(_crm):
    lid = lead(score=80, company="Pumps")
    first = crm.sync_lead(lid)
    _crm.deals.clear()                                   # менеджер удалил сделку в HubSpot
    with session() as db:
        identity.set_fact(db, lid, "budget_eur_month", "2600")
    out = crm.sync_lead(lid)
    assert out["status"] == "ok" and out["deal_id"] != first["deal_id"]
    assert facts(lid)["crm_deal_id"] == out["deal_id"] and len(_crm.deals) == 1
    _crm.contacts.clear()                                # удалили и контакт
    _crm.deals.clear()
    assert crm.sync_lead(lid, force=True)["status"] == "ok" and len(_crm.contacts) == 1


def test_note_says_manager_after_handoff(_crm):
    lid = lead(score=80, stage="contact", handoff="normal: wants a call")
    crm.sync_lead(lid)
    assert _crm.calls[-1][1]["payload"]["note"].startswith("Agent stage: manager")
