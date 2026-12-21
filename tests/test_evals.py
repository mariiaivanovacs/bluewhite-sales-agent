"""Проверка качества: правила ловят ошибки, прогон не трогает внешние системы, страница показывает итог."""

import json

import pytest
from fastapi.testclient import TestClient

from app import integrations, meetings, scoring, tools
from app.db import session
from app.llm import LLM
from app.main import app
from app.models import KbChunk, Lead
from jobs import evals
from tests.fakes import FakeOpenAI, message
from tests.test_dialog import triage

GOOD = {"tone": 5, "answered": True, "asked_again": False, "contradiction": False, "note_ru": "хорошо", "note_en": "good"}
SC = {s["id"]: s for s in evals.config()["scenarios"]}


def turn(out, said="Сколько стоит?", **kw):
    return {"in": said, "out": out, "route": "agent", "lang": "ru", "handoff": False, "tools": [], "may_call": True} | kw


def got(*turns, **kw):
    return {"turns": list(turns), "score": 70, "booked": False, "channels": ["web"], "facts": {}} | kw


def broken(g, lang="ru", **expect):
    return {c["rule"] for c in evals.check({"lang": lang, "expect": expect}, g) if not c["ok"]}


def test_config_has_the_twelve_conversations_and_every_goal_can_be_reached():
    assert len(SC) >= 12
    known = {"qualified", "booked", "score_min", "score_max", "says", "never", "tools", "no_handoff", "route", "route_first", "channels"}
    for s in SC.values():
        assert set(s["expect"]) <= known and s["steps"] and s["title"]["ru"] and s["title"]["en"]
        assert s.get("goal") != "booking" or (s["email"].endswith(".example") and s["nudge"])


@pytest.mark.parametrize(("reply", "bad"), [
    ("LinkedIn стоит от 1 200 € в месяц.", set()), ("Это 740 € в месяц.", {740}), ("Ваш бюджет 555 € понятен.", set()),
    ("Вместе 1 200 € и 900 €, итого 2 100 €.", set()), ("В кейсе потратили 7 777 €.", set())])
def test_invented_prices(reply, bad):
    with session() as db:
        db.add(KbChunk(namespace="x", url="u", lang="ru", kind="case", title="t", chunk_index=0, tokens=1,
                       text="Бюджет кампании 7 777 € и 17740 показов", content_hash="h", embedding=[0.0] * 1536))
    assert evals.invented_prices(reply, ["бюджет 555 евро"]) == bad


def test_rules_catch_each_mistake():
    assert broken(got(turn("LinkedIn стоит от 1 200 €. Какой у вас рынок?"))) == set()
    assert "promise" in broken(got(turn("Гарантируем 30 лидов в месяц.")))
    assert "language" in broken(got(turn("Our price list is public and starts from 900 euros a month.")))
    assert "one_question" in broken(got(turn("Какой рынок? Какой бюджет?")))
    assert "call_in_time" in broken(got(turn("Давайте созвонимся?", may_call=False)))
    assert "call_in_time" not in broken(got(turn("Давайте созвонимся?")))
    assert "answered" in broken(got(turn("Сбой", route="template:error")))
    assert {"booked", "score", "no_handoff", "tools", "one_lead", "says", "never"} == broken(
        got(turn("Вернём деньги.", handoff=True)), booked=True, score_min=80, no_handoff=True, tools=["kb_search"], channels=2,
        says=["GEO"], never=["верн[её]м деньги"])
    assert "route" in broken(got(turn("ok")), route="template:vendor_spam")


def fake(*replies, verdict=GOOD):
    return LLM(FakeOpenAI([x for r in replies for x in (triage("ru"), message(r))] + [message(json.dumps(verdict))]))


def test_one_conversation_from_start_to_verdict():
    r = evals.one(SC["cheap_site"], fake("Сайты у нас от 300 €. Подойдёт такой бюджет?"))
    assert r["passed"], r
    assert r["judge"]["tone"] == 5 and r["cost"] > 0 and r["turns"][0]["route"] == "agent"
    with session() as db:
        assert db.query(Lead).one().demo == evals.EVAL
    r = evals.one(SC["cheap_site"], fake("Сайты у нас от 300 €. Подойдёт такой бюджет?", verdict=GOOD | {"tone": 3}))
    assert not r["passed"]


def test_crash_is_a_failed_row_not_a_lost_run():
    r = evals.one(SC["cheap_site"], LLM(FakeOpenAI([triage("ru"), message("Сайты от 300 €.")])))   # судья не ответил
    assert r["crashed"] and not r["passed"] and evals.totals([r])["passed"] == 0


def test_client_books_step_by_step():
    sc, lid = SC["factory"], evals._lead("eval-client-0000000001")
    assert evals._client(sc, lid, []) == sc["nudge"]
    meetings.offer(lid, lang="ru")
    pick = evals._client(sc, lid, [])
    assert pick.startswith("Подходит ")
    assert evals._client(sc, lid, [pick]) == sc["email"]
    tools.email_request_code(lid, sc["email"])
    assert evals._client(sc, lid, [pick, sc["email"]]).isdigit()
    assert integrations.get("mailer", lid) is integrations._mock["mailer"]


def test_two_channels_stay_one_lead():
    g = evals.talk(SC["channels"], fake("Понятно. Какой бюджет?", "LinkedIn стоит от 1 200 € в месяц."))
    assert g["channels"] == ["telegram", "web"] and [t["channel"] for t in g["turns"]] == ["web", "telegram"]


def test_totals():
    def row(**kw):
        return {"passed": True, "qualified": False, "booked": False, "handoff": False, "cost": 0.02, "judge": GOOD, "checks": [],
                "turns": [{"route": "agent", "ms": 4000}] * 3} | kw
    t = evals.totals([row(qualified=True, booked=True), row(qualified=True, passed=False, handoff=True, checks=[
        {"rule": "prices", "ok": False, "note": "740, 80"}]), row(turns=[{"route": "template:vendor_spam", "ms": 500}], cost=0.0)])
    assert (t["passed"], t["total"], t["invented_prices"], t["clients"], t["handoff"]) == (2, 3, 2, 2, 1)
    assert (t["qualified"], t["qualified_booked"], t["messages_to_booking"], t["dialog_usd"]) == (2, 1, 3, 0.02)
    assert evals.totals([])["median_ms"] is None


def test_partial_run_keeps_the_other_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(evals, "RESULT", tmp_path / "r.json")
    monkeypatch.setattr(evals, "one", lambda s, m=None: {"id": s["id"], "passed": True, "qualified": False, "booked": False,
                                                         "handoff": False, "cost": 0, "judge": None, "checks": [], "turns": []})
    evals.RESULT.write_text(json.dumps(evals.run()))
    res = evals.run({"geo"})
    assert [r["id"] for r in res["scenarios"]] == list(SC)
    with pytest.raises(SystemExit):
        evals.run({"nope"})


def test_page_and_api(tmp_path, monkeypatch):
    c = TestClient(app)
    monkeypatch.setattr(evals, "RESULT", tmp_path / "r.json")
    assert c.get("/evals").status_code == 200 and c.get("/api/evals").status_code == 404
    evals.RESULT.write_text('{"at": "x", "scenarios": []}')
    assert c.get("/api/evals").json()["scenarios"] == []


@pytest.mark.parametrize(("role", "leader"), [("MD", True), ("Chief Commercial Officer", True), ("mdm specialist", False)])
def test_uk_job_titles_count_as_leaders(role, leader):
    assert bool(scoring.LEADER.search(role)) is leader
