import pytest
from sqlalchemy import select

from app.db import session
from app.integrations import get
from app.llm import LLM, BudgetExceeded, cost_of, spent_today
from app.models import Trace
from app.ratelimit import hit
from tests.fakes import FakeOpenAI, message, server_error, usage


def test_cost_matches_price_table():
    # 1M вход по 2 $ + 1M выход по 10 $ = 12 $
    assert cost_of("gpt-6.2-sol", usage(1_000_000, 1_000_000)) == 12.0


def test_cost_counts_cached_input_at_cached_price():
    # 1M входа, из них 600K из кэша: 400K * 2 + 600K * 0.10 = 0.80 + 0.06
    assert cost_of("gpt-6.2-sol", usage(inp=1_000_000, out=0, cached=600_000)) == pytest.approx(0.86)


def test_call_records_spend_and_trace():
    llm = LLM(FakeOpenAI([message("hi", usage(10_000, 1_000))]))
    llm.create(instructions="s", input=[{"role": "user", "content": "x"}], lead_id=7, channel="web")
    assert spent_today() == pytest.approx(0.03)  # 10K*2 + 1K*10
    with session() as db:
        t = db.scalars(select(Trace)).one()
    assert (t.kind, t.model, t.lead_id, t.status) == ("llm", "gpt-6.2-sol", 7, "ok")


def test_requests_are_not_stored_at_openai():
    fake = FakeOpenAI([message()])
    LLM(fake).create(input=[{"role": "user", "content": "x"}])
    assert fake.calls[0]["store"] is False


def test_primary_failure_goes_to_fallback_model():
    fake = FakeOpenAI([server_error(), message("from luna")])
    resp = LLM(fake).create(input=[{"role": "user", "content": "x"}])
    assert resp.output_text == "from luna"
    assert fake.calls[1]["model"] == "gpt-6-luna"
    with session() as db:
        statuses = [t.status for t in db.scalars(select(Trace).order_by(Trace.id))]
    assert statuses == ["error", "ok"]  # ошибка не проглочена, видна в трассе


def test_budget_exceeded_blocks_call_without_api_request():
    fake = FakeOpenAI([message(u=usage(1_000_000, 0))])  # 2 $ = лимит
    llm = LLM(fake)
    llm.create(input=[{"role": "user", "content": "x"}])
    with pytest.raises(BudgetExceeded):
        llm.create(input=[{"role": "user", "content": "y"}])
    assert len(fake.calls) == 1


def test_rate_limit_per_key():
    from datetime import timedelta
    assert all(hit("ip:1.1.1.1", 3, timedelta(hours=1)) for _ in range(3))
    assert hit("ip:1.1.1.1", 3, timedelta(hours=1)) is False
    assert hit("ip:2.2.2.2", 3, timedelta(hours=1)) is True  # другой IP не задет


def test_mock_crm_same_email_is_same_contact():
    crm = get("crm")
    a = crm.sync({"contact": {"email": "a@b.c"}, "deal": {"dealname": "x"}})
    b = crm.sync({"contact": {"email": "a@b.c"}, "deal": {"dealname": "x"}, "deal_id": a["deal_id"]})
    assert a["contact_id"] == b["contact_id"] and a["deal_id"] == b["deal_id"]


def test_language_sticks_when_message_is_only_an_email_or_code():
    from app import guards
    assert guards.detect_lang("sales@baltic-coldchain.example", default="?") == "?"
    assert guards.detect_lang("123456", default="?") == "?"
    assert guards.lang_of(["Добрый день, пришлите предложение", "sales@baltic-coldchain.example"]) == "ru"
    assert guards.lang_of(["Hi, please send a proposal", "482913"]) == "en"
    assert guards.lang_of(["ok"]) == "ru"
