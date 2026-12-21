"""Слайс 8: встреча через Cal.com. Номера в именах = номера случаев в docs/calendar.md."""

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import crm, identity, integrations, meetings, stages, tools
from app.db import session
from tests.fakes import calls, fcall, message, triage
from tests.test_agent import facts, run

RIGA = ZoneInfo("Europe/Riga")
# понедельник 21 декабря 2026, 08:00 по Риге
MON_8 = datetime(2026, 12, 21, 8, 0, tzinfo=RIGA).astimezone(UTC)


@pytest.fixture(autouse=True)
def _cal():
    c = integrations.get("calendar")
    c.calls.clear()
    c.bookings.clear()
    c.taken.clear()
    c.fail_next = 0
    integrations.get("messenger").calls.clear()
    return c


def lead(ext="sess-meet-000000000001", email=None, **f):
    with session() as db:
        lid = identity.resolve_lead(db, "web", ext).id
        for k, v in f.items():
            identity.set_fact(db, lid, k, str(v))
        if email:
            identity._link_proven(db, identity._active(db, lid), "email", email, reason="test")
    return lid


def at(day, hh, mm=0):
    return datetime(2026, 12, day, hh, mm, tzinfo=RIGA).astimezone(UTC)


# ---------------------------------------------------------------- выбор слотов (чистые правила)

def test_case5_three_slots_on_different_days_not_too_soon():
    starts = [at(d, h, m) for d in (21, 22, 23, 24) for h in range(9, 17) for m in (0, 30)]
    got = meetings.pick(starts, "Europe/Riga", MON_8 + timedelta(hours=1))   # сейчас 9:00
    assert len(got) == 3
    assert len({g.astimezone(RIGA).date() for g in got}) == 3
    assert got[0] >= MON_8 + timedelta(hours=3)                              # не раньше чем через 2 часа
    assert [g.astimezone(RIGA).hour for g in got] == [11, 14, 11]            # утро-день-утро


def test_case6_one_day_gives_start_middle_end():
    starts = [at(22, h) for h in range(9, 17)]
    got = meetings.pick(starts, "Europe/Riga", MON_8, one_day=True)
    assert [g.astimezone(RIGA).hour for g in got] == [9, 13, 16]


def test_case5_few_free_days_still_spread():
    starts = [at(22, h) for h in range(9, 17)]
    got = meetings.pick(starts, "Europe/Riga", MON_8)
    assert len(got) == 3 and min(abs((a - b).total_seconds()) for a in got for b in got if a != b) >= 3 * 3600


@pytest.mark.parametrize("tz,want", [("Europe/Berlin", "Europe/Berlin"), ("Berlin", None), ("Mars/Base", None),
                                     ("", None), (None, None)])
def test_case4_only_real_time_zones_are_kept(tz, want):
    assert meetings.valid_tz(tz) == want


def test_case3_labels_say_whose_time():
    assert meetings.label(at(22, 15), "Europe/Riga", "ru") == "вт, 22 дек, 15:00 (по Риге)"
    assert meetings.label(at(22, 15), "Europe/Berlin", "en") == "Tue 22 Dec, 14:00 (Berlin time)"


# ---------------------------------------------------------------- предложение и бронь

def test_case3_unknown_tz_is_riga_and_slots_are_remembered(_cal):
    lid = lead()
    out = meetings.offer(lid, lang="ru", now=MON_8)
    assert out["timezone"] == "Europe/Riga" and out["timezone_assumed"] is True
    assert len(out["slots"]) == 3 and "по Риге" in out["slots"][0]["label"]
    assert "Riga time" in out["next"]
    assert len(json.loads(facts(lid)["offered_slots"])) == 3


def test_case4_lead_tz_is_used(_cal):
    lid = lead(timezone="Europe/Berlin")
    out = meetings.offer(lid, lang="en", now=MON_8)
    assert out["timezone_assumed"] is False and "Berlin time" in out["slots"][0]["label"]
    assert _cal.calls[-1][1]["tz"] == "Europe/Berlin"


def test_case6_full_day_falls_back_to_other_days(_cal):
    lid = lead()
    _cal.taken |= {at(23, 9).isoformat() for _ in [0]} | {(at(23, 9) + timedelta(minutes=30 * i)).isoformat()
                                                          for i in range(16)}
    out = meetings.offer(lid, day="2026-12-23", lang="ru", now=MON_8)
    assert out["slots"] and "nearest other times" in out["next"]
    assert all("23 дек" not in s["label"] for s in out["slots"])


def test_case8_no_verified_email_means_no_booking(_cal):
    lid = lead(claimed_email="someone@else.example")
    meetings.offer(lid, now=MON_8)
    with pytest.raises(meetings.MeetingDenied, match="need_verified_email"):
        meetings.book(lid, "1", now=MON_8)
    assert not _cal.bookings


def test_case7_only_offered_slot_ids(_cal):
    lid = lead(email="ceo@pumps.example")
    meetings.offer(lid, now=MON_8)
    with pytest.raises(meetings.MeetingDenied, match="pick one of the slot ids"):
        meetings.book(lid, "7", now=MON_8)


def test_booking_happy_path_then_case10_11(_cal):
    lid = lead(email="ceo@pumps.example", company="Pumps", score=80)
    offered = meetings.offer(lid, lang="ru", now=MON_8)
    out = meetings.book(lid, "2", lang="ru", now=MON_8)
    assert out["booked"] and out["label"] == offered["slots"][1]["label"]
    assert out["invitation_sent_to"] == "ce***@pumps.example"
    b = _cal.calls[-1][1]
    assert b["email"] == "ceo@pumps.example" and b["lang"] == "ru" and b["start"].endswith("Z")
    assert b["notes"] == "О компании: Pumps"             # 24: клиент видит этот текст
    f = facts(lid)
    assert f["stage"] == "booked" and f["meeting_uid"].startswith("mock-booking-") and f["offered_slots"] == "[]"
    assert any("Встреча назначена" in c[1]["text"] for c in integrations.get("messenger").calls)
    # 11: повтор того же вызова — та же встреча; 10: другое время — отказ, второй брони нет
    with session() as db:
        identity.set_fact(db, lid, "offered_slots", json.dumps([{"id": "2", "start": f["meeting_at"]},
                                                                {"id": "3", "start": at(24, 11).isoformat()}]))
    assert meetings.book(lid, "2", now=MON_8)["already"] is True
    with pytest.raises(meetings.MeetingDenied, match="already booked"):
        meetings.book(lid, "3", now=MON_8)
    assert len(_cal.bookings) == 1
    assert meetings.offer(lid, now=MON_8)["already_booked"]


def test_case9_slot_taken_gives_fresh_slots(_cal):
    lid = lead(email="ceo@pumps.example")
    first = meetings.offer(lid, now=MON_8)
    _cal.taken.add(json.loads(facts(lid)["offered_slots"])[0]["start"])
    out = meetings.book(lid, "1", now=MON_8)
    assert out["booked"] is False and out["reason"] == "slot_taken" and len(out["slots"]) == 3
    assert out["slots"][0]["label"] != first["slots"][0]["label"]
    assert "meeting_at" not in facts(lid)


def test_case13_calendar_down_tells_model_and_manager(_cal):
    lid = lead()
    _cal.fail_next = 1
    with pytest.raises(tools.ToolDenied, match="calendar_unavailable"):
        tools.calendar_free_slots(lid)
    assert any("Календарь недоступен" in c[1]["text"] for c in integrations.get("messenger").calls)


def test_case16_noise_gets_no_meeting(_cal):
    lid = lead(lead_type="vendor_spam")
    with pytest.raises(meetings.MeetingDenied):
        meetings.offer(lid, now=MON_8)


def test_case14_after_booking_stage_and_crm(_cal):
    lid = lead(email="ceo@pumps.example", company="Pumps", score=80)
    meetings.offer(lid)
    meetings.book(lid, "1")
    assert stages.plan(facts(lid), "wants_call", 9).stage == "booked"
    assert stages.plan(facts(lid), "wants_call", 9).may_offer_call is False
    crm_mock = integrations.get("crm")
    crm.sync_lead(lid)
    p = crm_mock.calls[-1][1]["payload"]
    assert p["deal"]["dealstage"] == "appointmentscheduled" and "Meeting booked via Cal.com" in p["note"]


# ---------------------------------------------------------------- через агента (живой ход с поддельной моделью)

QUAL = {"niche": "насосы", "market": "Германия", "budget_eur_month": "2000", "role": "owner", "score": "80"}


def test_case1_calendar_blocked_when_not_ready(_cal):
    lead(ext="sess-meet-notready-0001", **QUAL)
    _r, fake = run("Мы пока просто присматриваемся, не раньше весны", [
        triage("ru", signal="not_ready"), calls(fcall("calendar_free_slots", {})),
        message("Понимаю. Цены: от 1 200 € в месяц. Чем занимаетесь?")], ext="sess-meet-notready-0001")
    assert not _cal.calls
    outs = [i for c in fake.calls for i in c.get("input", []) if isinstance(i, dict)
            and i.get("type") == "function_call_output"]
    assert any("denied" in o["output"] for o in outs)


def test_case2_answering_offer_opens_calendar_and_reply_may_list_times(_cal):
    lid = lead(ext="sess-meet-answer-00001", **QUAL, call_offered_turn="0")
    r, _fake = run("давайте во вторник", [
        triage("ru"), calls(fcall("calendar_free_slots", {"day": "2026-12-29"})),
        message("Есть время во вторник:\n- вт, 29 дек, 09:00 (по Риге)\nКакое подходит?")],
        ext="sess-meet-answer-00001")
    assert _cal.calls and r.route == "agent" and "pushy_call" not in r.filters
    assert json.loads(facts(lid)["offered_slots"])
    assert r.slots and all(s["label"] and s["id"] for s in r.slots)       # кнопки под ответом в виджете


def test_case7_new_search_keeps_earlier_offer_ids(_cal):
    lid = lead(email="ceo@pumps.example")
    first = meetings.offer(lid, now=MON_8)
    meetings.offer(lid, day="2026-12-24", now=MON_8)
    ids = [s["id"] for s in json.loads(facts(lid)["offered_slots"])]
    assert ids[:3] == ["1", "2", "3"] and len(ids) == len(set(ids)) > 3
    out = meetings.book(lid, "2", now=MON_8)
    assert out["label"] == first["slots"][1]["label"]


def test_case6_named_time_comes_first_if_free(_cal):
    lid = lead(timezone="Europe/Berlin")
    out = meetings.offer(lid, day="2026-12-22", time="14:00", lang="en", now=MON_8)
    assert out["slots"][0]["label"] == "Tue 22 Dec, 14:00 (Berlin time)"


def test_case7_next_turn_sees_offered_slot_ids(_cal):
    from app import agent
    lid = lead(email="ceo@pumps.example")
    meetings.offer(lid, lang="ru", now=datetime.now(UTC))
    note = agent._context_note("web", "ru", facts(lid))["content"]
    assert "offered_call_slots" in note and '"slot_id": "1"' in note


# ---------------------------------------------------------------- панель: календарь и воронка

def test_admin_calendar_shows_booked_meeting_and_free_time(_cal):
    from fastapi.testclient import TestClient

    from app.main import app
    lid = lead(ext="sess-meet-admin-000001", email="ceo@pumps.example", company="Pumps", score=80)
    meetings.offer(lid)
    meetings.book(lid, "1")
    at = datetime.fromisoformat(facts(lid)["meeting_at"])
    d = TestClient(app, headers={"X-BW-Panel": "1"}).get("/api/admin/calendar", params={"start": at.date().isoformat()}).json()
    m = next(x for x in d["meetings"] if x["lead_id"] == lid)
    assert m["who"] == "Pumps" and m["time"] == at.astimezone(RIGA).strftime("%H:%M")
    assert m["time"] not in d["free"].get(m["day"], [])          # занятое время не показано свободным
    assert any(x["lead_id"] == lid for x in d["upcoming"])


def test_admin_crm_pipeline_columns(_cal):
    from fastapi.testclient import TestClient

    from app.main import app
    hot = lead(ext="sess-meet-crm-0000001", email="a@hot.example", company="HotCo", score=80,
               budget_eur_month=2000)
    lead(ext="sess-meet-crm-0000002", company="ColdCo", score=10)
    lead(ext="sess-meet-crm-0000003", company="Spam", score=0, lead_type="vendor_spam")
    crm.sync_lead(hot)
    d = TestClient(app, headers={"X-BW-Panel": "1"}).get("/api/admin/crm").json()
    cols = {c["key"]: c["deals"] for c in d["columns"]}
    deal = next(x for x in cols["qualifiedtobuy"] if x["lead_id"] == hot)
    assert deal["amount"] == "2000" and deal["priority"] == "high" and deal["contact"]["email"] == "a@hot.example"
    names = [x["dealname"] for c in cols.values() for x in c]
    assert not any("ColdCo" in n or "Spam" in n for n in names)
    assert d["kept_out"].get("score below threshold") and d["kept_out"].get("spam / job seekers")


def test_widget_history_keeps_slot_buttons_and_meeting_card(_cal):
    from fastapi.testclient import TestClient

    from app.agent import Reply, _save_reply
    from app.main import app
    lid = lead(ext="sess-meet-hist-000001")
    _save_reply(lid, "web", Reply("Выберите время ниже", lid, slots=[{"id": "1", "label": "вт, 22 дек, 14:00"}]))
    _save_reply(lid, "web", Reply("Готово", lid, meeting={"label": "вт, 22 дек, 14:00", "url": None}))
    msgs = TestClient(app, headers={"X-BW-Panel": "1"}).post("/api/history", json={"session_id": "sess-meet-hist-000001"}).json()["messages"]
    assert msgs[-2]["slots"][0]["label"] == "вт, 22 дек, 14:00" and msgs[-1]["meeting"]["label"]


# ---------------------------------------------------------------- часть дня: «после обеда», «до 12»

def _hours(monkeypatch, starts, **kw):
    monkeypatch.setattr(integrations.get("calendar"), "free_slots", lambda *a: [s.isoformat() for s in starts])
    lid = lead(**kw.pop("facts", {}))
    out = meetings.offer(lid, now=MON_8, lang="en", **kw)
    return [s["label"].split(", ")[1][:5] for s in out["slots"]], out


@pytest.mark.parametrize("kw,ok", [
    ({"day": "2026-12-22", "after": "13:00"}, lambda h: h >= 13), ({"day": "2026-12-22", "before": "12:00"}, lambda h: h < 12),
    ({"after": "13:00"}, lambda h: h >= 13), ({"after": "11:00", "before": "14:00"}, lambda h: 11 <= h < 14),
])
def test_part_of_day_is_respected(monkeypatch, kw, ok):
    starts = [at(d, h, m) for d in (22, 23, 24) for h in range(9, 17) for m in (0, 30)]
    got, out = _hours(monkeypatch, starts, **kw)
    assert len(got) == 3 and all(ok(int(h[:2])) for h in got) and "nearest" not in out.get("next", "")


def test_part_of_day_uses_their_time_zone(monkeypatch):
    got, _ = _hours(monkeypatch, [at(22, h) for h in range(9, 17)], day="2026-12-22", after="13:00",
                    facts={"timezone": "Europe/London"})
    assert got == ["13:00", "14:00"]        # в Риге это 15 и 16 часов


def test_nothing_in_that_part_of_day_offers_nearest_and_says_so(monkeypatch):
    got, out = _hours(monkeypatch, [at(22, 9), at(22, 10)], day="2026-12-22", after="13:00")
    assert got == ["09:00", "10:00"] and "Say so" in out["next"]


def test_unreadable_part_of_day_is_ignored(monkeypatch):
    got, _ = _hours(monkeypatch, [at(22, 9), at(22, 15)], day="2026-12-22", after="lunch")
    assert got == ["09:00", "15:00"]


# ---------------------------------------------------------------- случай 8: выбрал время -> почта -> код -> встреча есть

CODE_SID = "sess-meet-code-000001"


def chose(slot="1", ext=CODE_SID, book_first=True, **f):
    """Лид выбрал время, бот попросил почту и отправил код. Возвращает (лид, код)."""
    lid = lead(ext=ext, **f)
    meetings.offer(lid, lang="ru")
    if book_first:
        with pytest.raises(tools.ToolDenied, match="need_verified_email"):
            tools.calendar_book(lid, slot)
    tools.email_request_code(lid, "ceo@pumps.example")
    return lid, integrations.get("mailer").calls[-1][1]["body"].split("\n")[0].split(": ")[1]


def test_code_books_the_chosen_time_without_the_model(_cal):
    lid, code = chose("2")
    start = json.loads(facts(lid)["offered_slots"])[1]["start"]
    r, _ = run(code, [], ext=CODE_SID)
    f = facts(lid)
    assert f["meeting_at"] == start and f["stage"] == "booked" and len(_cal.bookings) == 1
    assert "звонок назначен" in r.text and r.meeting["label"] in r.text and "ce***@pumps.example" in r.text
    assert not f["wanted_slot"] and f["offered_slots"] == "[]"


def test_wrong_code_does_not_book(_cal):
    _lid, code = chose()
    run("000000" if code != "000000" else "111111", [], ext=CODE_SID)
    assert not _cal.bookings
    run(code, [], ext=CODE_SID)
    assert len(_cal.bookings) == 1


def test_code_when_the_time_was_taken_offers_new_times(_cal):
    lid, code = chose()
    _cal.taken.add(json.loads(facts(lid)["offered_slots"])[0]["start"])
    r, _ = run(code, [], ext=CODE_SID)
    assert not _cal.bookings and len(r.slots) == 3 and "заняли" in r.text and r.meeting is None


def test_code_when_calendar_is_down_is_honest_and_calls_the_manager(_cal):
    _lid, code = chose()
    _cal.fail_next = 1
    r, _ = run(code, [], ext=CODE_SID)
    assert "пока не назначен" in r.text and r.route == "template:code_ok"
    assert any("Подтвердите вручную" in c[1]["text"] for c in integrations.get("messenger").calls)


def test_code_without_a_choice_asks_for_the_time(_cal):
    _lid, code = chose(book_first=False)
    r, _ = run(code, [], ext=CODE_SID)
    assert not _cal.bookings and len(r.slots) == 3 and "выбрать время" in r.text


def test_code_while_a_manager_leads_does_not_book(_cal):
    lid, code = chose()
    with session() as db:
        identity._active(db, lid).paused_at = datetime.now(UTC)
    r, _ = run(code, [], ext=CODE_SID)
    assert not _cal.bookings and "подтвердит менеджер" in r.text


def test_code_when_this_email_already_has_a_meeting(_cal):
    old = lead(ext="sess-meet-old-0000001", email="ceo@pumps.example")
    meetings.offer(old)
    meetings.book(old, "1")
    lid, code = chose("2")
    r, _ = run(code, [], ext=CODE_SID)                       # разговоры склеились, встреча пришла со старым
    assert len(_cal.bookings) == 1 and "уже назначен" in r.text and r.meeting["label"] in r.text
    assert facts(lid)["meeting_at"]


def test_choice_is_dropped_when_old_or_when_they_ask_another_day(_cal):
    lid, _ = chose()
    assert meetings.after_email(lid, "ru", now=datetime.now(UTC) + timedelta(hours=3)) is None
    day = (datetime.now(UTC) + timedelta(days=9)).date()
    while day.weekday() > 4:
        day += timedelta(days=1)
    meetings.offer(lid, day=day.isoformat())
    assert not facts(lid)["wanted_slot"]


@pytest.mark.parametrize("lang,word", [("en", "call is booked"), ("lv", "zvans ir ieplānots")])
def test_other_languages_and_telegram_list(_cal, lang, word):
    lid, _ = chose()
    with session() as db:
        identity._link_proven(db, identity._active(db, lid), "email", "ceo@pumps.example", reason="test")
    _cal.taken.add(json.loads(facts(lid)["offered_slots"])[0]["start"])
    out = meetings.after_email(lid, lang, channel="telegram")
    assert out["text"].count("\n- ") == 3                   # в Telegram кнопок нет: время списком
    meetings.offer(lid)
    with session() as db:
        s = json.loads(facts(lid)["offered_slots"])[-1]
        identity.set_fact(db, lid, "wanted_slot", json.dumps(s | {"at": datetime.now(UTC).isoformat()}))
    assert word in meetings.after_email(lid, lang)["text"]


# ---------------------------------------------------------------- 20-24: отмена, перенос, склейка

def met(ext="sess-meet-cancel-00001", **f):
    lid = lead(ext=ext, email="ceo@pumps.example", **f)
    meetings.offer(lid)
    meetings.book(lid, "1")
    return lid, facts(lid)["meeting_uid"], datetime.now(UTC) + timedelta(minutes=6)


def told():
    return " ".join(c[1]["text"] for c in integrations.get("messenger").calls)


def test_case20_cancelled_meeting_is_gone_everywhere(_cal):
    lid, uid, later = met(**QUAL)
    at_ = facts(lid)["meeting_at"]
    _cal.bookings[uid]["status"] = "cancelled"
    assert meetings.refresh_all(later) == 1
    f = facts(lid)
    assert not f["meeting_at"] and f["meeting_cancelled"] == at_ and f["stage"] != "booked"
    assert "Встреча отменена" in told()
    p = integrations.get("crm").calls[-1][1]["payload"]
    assert p["deal"]["dealstage"] != "appointmentscheduled" and "cancelled" in p["note"]
    assert meetings.refresh_all(later + timedelta(minutes=6)) == 0            # второй раз не сообщаем
    assert meetings.offer(lid)["slots"]                                       # можно выбрать новое время
    meetings.book(lid, json.loads(facts(lid)["offered_slots"])[0]["id"])
    assert facts(lid)["meeting_at"] and not facts(lid)["meeting_cancelled"]


def test_case20_agent_knows_before_it_answers(_cal):
    lid, uid, _ = met(ext="sess-meet-cancel-00002")
    _cal.bookings[uid]["status"] = "cancelled"
    with session() as db:
        identity.set_fact(db, lid, "meeting_checked", (datetime.now(UTC) - timedelta(minutes=2)).isoformat())
    _r, fake = run("встреча в силе?", [triage("ru"), message("Нет, звонок отменён. Подобрать новое время?")],
                   ext="sess-meet-cancel-00002")
    asked = json.dumps(fake.calls, ensure_ascii=False, default=str)
    assert "NO call booked now" in asked and "meeting_booked:" not in asked


def test_case20_no_reminder_after_cancel(_cal):
    from app.models import Lead
    from jobs import followups
    lid, uid, later = met(**QUAL)
    _cal.bookings[uid]["status"] = "cancelled"
    meetings.refresh_all(later)
    with session() as db:
        for m in identity.thread(db, lid):
            db.delete(m)
        identity.add_message(db, lid, "email", "in", "Спасибо", created_at=datetime.now(UTC) - timedelta(hours=25))
        identity.add_message(db, lid, "email", "out", "Ответ", meta={"route": "agent"},
                             created_at=datetime.now(UTC) - timedelta(hours=25) + timedelta(seconds=5))
        c = followups.check(db, db.get(Lead, lid), datetime(2026, 12, 23, 10, 0, tzinfo=UTC))
    assert c.why


def test_case21_moved_meeting_follows_the_chain(_cal):
    lid, uid, later = met()
    new = (datetime.fromisoformat(facts(lid)["meeting_at"]) + timedelta(days=1)).astimezone(UTC).isoformat()
    _cal.bookings[uid] |= {"status": "cancelled", "moved_to": "mid-uid"}
    _cal.bookings["mid-uid"] = {"start": new, "status": "cancelled", "moved_to": "new-uid"}
    _cal.bookings["new-uid"] = {"start": new.replace("+00:00", "Z")}
    assert meetings.refresh_all(later) == 1
    f = facts(lid)
    assert f["meeting_uid"] == "new-uid" and datetime.fromisoformat(f["meeting_at"]) == datetime.fromisoformat(new)
    assert "new-uid" in f["meeting_url"] and "перенесена" in told() and not f["meeting_cancelled"]


@pytest.mark.parametrize("how", ["down", "unknown", "same"])
def test_case22_doubt_never_cancels(_cal, how):
    lid, _uid, later = met()
    at_ = facts(lid)["meeting_at"]
    if how == "down":
        _cal.fail_next = 1
    if how == "unknown":
        _cal.bookings.clear()
    integrations.get("messenger").calls.clear()
    assert meetings.refresh_all(later) == 0 and facts(lid)["meeting_at"] == at_ and not told()


def test_checks_are_not_too_frequent(_cal):
    lid, _uid, later = met()
    n = len(_cal.calls)
    assert meetings.refresh(lid) is None and len(_cal.calls) == n            # только что забронировали
    meetings.refresh_all(later)
    meetings.refresh_all(later + timedelta(minutes=1))
    assert len(_cal.calls) == n + 1


def test_history_card_goes_off_after_cancel_and_own_message_id_is_returned(_cal):
    from fastapi.testclient import TestClient

    from app.agent import Reply, _save_reply
    from app.main import app
    ext = "sess-meet-card-000001"
    lid, uid, later = met(ext=ext)
    _save_reply(lid, "web", Reply("Готово", lid, meeting={"label": "x", "url": facts(lid)["meeting_url"]}))
    c = TestClient(app)

    def card():
        return c.post("/api/history", json={"session_id": ext}).json()["messages"][-1]["meeting"]
    assert card()["off"] is False
    _cal.bookings[uid]["status"] = "cancelled"
    meetings.refresh_all(later)
    assert card()["off"] is True
    r, _ = run("ок", [triage("ru"), message("Хорошо. Какой рынок вам интересен?")], ext=ext)
    msgs = c.post("/api/history", json={"session_id": ext}).json()["messages"]
    assert {m["id"] for m in msgs[-2:]} == set(r.message_ids)


def test_case24_invitation_text_has_nothing_internal():
    f = {"company": "Metal", "niche": "конструкции", "market": "Германия"}
    assert meetings.invitation_notes(f, "ru") == "О компании: Metal, конструкции. Интересующий рынок: Германия"
    assert meetings.invitation_notes(f, "lv").startswith("About the company: Metal")
    assert meetings.invitation_notes({}, "ru") == ""


def test_n8n_status_request_is_signed_and_short(monkeypatch):
    import base64

    import httpx

    from app.integrations import n8n_calendar
    from app.settings import Settings
    seen = {}

    def post(url, json, headers, timeout):
        seen.update(body=base64.b64decode(json["payload_b64"]).decode(), timeout=timeout)
        return httpx.Response(200, json={"status": "cancelled"})
    monkeypatch.setattr(n8n_calendar.httpx, "post", post)
    out = n8n_calendar.N8nCalendar(Settings(n8n_webhook_secret="test")).status("abcDEF123456")
    assert out["status"] == "cancelled" and "abcDEF123456" in seen["body"] and seen["timeout"] < 10
