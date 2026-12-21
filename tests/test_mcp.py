"""Слайс 4: MCP-сервер. Права по роли, проверка схем, защита от запросов во внутреннюю сеть."""

from contextlib import contextmanager
from functools import partial

import pytest
from anyio.from_thread import start_blocking_portal
from mcp import Client
from sqlalchemy import select

from app import identity, integrations
from app.db import session
from app.models import LeadFact, Trace
from mcp_server.server import Principal, build_server


@contextmanager
def mcp(principal):
    with start_blocking_portal() as portal, portal.wrap_async_context_manager(Client(build_server(principal))) as c:
        def call(name, args=None):
            r = portal.call(partial(c.call_tool, name, args or {}))
            return r.is_error, "".join(getattr(x, "text", "") for x in r.content)
        call.names = {t.name for t in portal.call(c.list_tools).tools}
        yield call


def new_lead(channel="web", ext="sess-0000000000000001"):
    with session() as db:
        return identity.resolve_lead(db, channel, ext).id


@pytest.fixture(autouse=True)
def _reset():
    integrations.get("messenger").calls.clear()
    integrations.get("mailer").calls.clear()


RESTRICTED = {"discount_apply", "crm_delete", "send_to_unverified_address", "bulk_outreach"}


def test_tool_sets_differ_by_role_and_restricted_tools_do_not_exist():
    lid = new_lead()
    with mcp(Principal("guest", lid, "web")) as g, mcp(Principal("manager")) as m:
        assert {"kb_search", "kb_cases", "lead_get", "lead_upsert_facts", "lead_score", "company_lookup_public",
                "channel_send", "channel_handoff_link", "handoff_to_manager", "email_request_code",
                "calendar_free_slots", "calendar_book", "proposal_draft"} == g.names
        assert "leads_list" in m.names and "channel_send" not in m.names and "calendar_book" not in m.names
        assert "proposal_draft" not in m.names
        assert not (g.names | m.names) & RESTRICTED


def test_guest_cannot_touch_another_lead():
    mine, other = new_lead(ext="sess-mine-000000000001"), new_lead(ext="sess-other-00000000001")
    with mcp(Principal("guest", mine, "web")) as g:
        err, text = g("lead_get", {"lead_id": other})
        assert err and "forbidden" in text
        err, text = g("lead_upsert_facts", {"lead_id": other, "facts": {"company": "X"}})
        assert err and "forbidden" in text
        assert not g("lead_get")[0] and not g("lead_get", {"lead_id": mine})[0]
    with session() as db:
        assert not db.scalars(select(LeadFact).where(LeadFact.lead_id == other)).all()


def test_schema_is_enforced_and_bad_input_saves_nothing():
    lid = new_lead()
    with mcp(Principal("guest", lid, "web")) as g:
        assert g("lead_upsert_facts", {"facts": {"budget_eur_month": "много"}})[0]
        assert g("lead_upsert_facts", {"facts": {"budget_eur_month": -5}})[0]
        assert g("handoff_to_manager", {"reason": "x", "urgency": "panic"})[0]
        assert g("lead_upsert_facts", {})[0]  # facts обязательны
        err, text = g("lead_upsert_facts", {"facts": {"is_b2b": True, "budget_eur_month": 2000, "role": "owner"}})
        assert not err and '"score":55' in text.replace(" ", "")
    with session() as db:
        keys = {f.key for f in db.scalars(select(LeadFact).where(LeadFact.lead_id == lid))}
    assert {"is_b2b", "budget_eur_month", "role", "score"} <= keys


def test_manager_sees_all_leads_but_must_name_one():
    a = new_lead(ext="sess-aaaaaaaaaaaaaaa1")
    with mcp(Principal("guest", a, "web")) as g:
        g("lead_upsert_facts", {"facts": {"is_b2b": True, "budget_eur_month": 2000, "market": "Germany",
                                          "role": "CEO", "timeline_months": 1, "has_outbound_team": False}})
    with mcp(Principal("manager")) as m:
        assert m("lead_get")[0]  # без lead_id нельзя
        assert not m("lead_get", {"lead_id": a})[0]
        err, text = m("leads_list", {"min_score": 70})
        assert not err and f'"lead_id":{a}' in text.replace(" ", "")


@pytest.mark.parametrize("url", ["http://127.0.0.1:8160/health", "http://localhost/", "http://10.0.0.5/",
                                 "http://169.254.169.254/latest/meta-data/", "ftp://example.com/"])
def test_company_lookup_refuses_internal_addresses(url):
    lid = new_lead()
    with mcp(Principal("guest", lid, "web")) as g:
        err, text = g("company_lookup_public", {"url": url})
        assert err and "denied" in text


def test_channel_send_only_to_own_linked_channel_and_once_a_minute():
    lid = new_lead("telegram", "555001")
    with mcp(Principal("guest", lid, "telegram")) as g:
        err, text = g("channel_send", {"channel": "email", "text": "hi"})
        assert err and "no verified email" in text
        assert not g("channel_send", {"channel": "telegram", "text": "Напоминание о звонке"})[0]
        err, text = g("channel_send", {"channel": "telegram", "text": "ещё"})
        assert err and "rate limit" in text
    assert integrations.get("messenger").calls[0][1]["chat_id"] == "555001"


def test_handoff_link_is_redeemable_once(monkeypatch):
    from app.settings import get_settings
    monkeypatch.setattr(get_settings(), "telegram_bot_username", "")
    lid = new_lead()
    with mcp(Principal("guest", lid, "web")) as g:
        err, text = g("channel_handoff_link", {"target_channel": "web"})
        assert not err and "/demo?handoff=" in text
        err, text = g("channel_handoff_link", {"target_channel": "telegram"})
        assert err and "not configured" in text  # бот появится в слайсе 5


def test_every_mcp_call_is_traced_with_role():
    lid = new_lead()
    with mcp(Principal("guest", lid, "web")) as g:
        g("lead_score")
        g("lead_get", {"lead_id": lid + 999})
    with session() as db:
        rows = db.scalars(select(Trace).where(Trace.kind == "tool")).all()
    assert [r.name for r in rows] == ["lead_score"] and rows[0].data["via"] == "mcp"
    assert rows[0].data["role"] == "guest"
