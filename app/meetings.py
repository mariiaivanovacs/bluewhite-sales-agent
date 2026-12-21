"""Встреча с менеджером: какие слоты предложить и как забронировать. Решает код, не модель:
модель выбирает только номер из предложенного списка. Случаи: docs/calendar.md."""

import json
import logging
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text

from app import identity, integrations
from app.db import session
from app.integrations.base import SlotTaken
from app.models import Lead, LeadFact
from app.settings import get_settings
from app.trace import span

log = logging.getLogger("meetings")

MIN_NOTICE = timedelta(hours=2)
LOOKAHEAD_DAYS = 7
MAX_SLOTS = 3
PREFERRED_HOURS = (10, 14, 11)  # утро, день, утро: на разные дни
NOISE = {"vendor_spam", "jobseeker"}
WD = {"ru": ["пн", "вт", "ср", "чт", "пт", "сб", "вс"], "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
      "lv": ["P", "O", "T", "C", "Pk", "S", "Sv"]}
MON = {"ru": ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"],
       "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
       "lv": ["janv.", "febr.", "marts", "apr.", "maijs", "jūn.", "jūl.", "aug.", "sept.", "okt.", "nov.", "dec."]}


class MeetingDenied(Exception):
    """Причина для модели: что сказать или сделать вместо брони."""


def valid_tz(name: str | None) -> str | None:
    if not name or "/" not in name:
        return None
    try:
        ZoneInfo(name)
        return name
    except (ZoneInfoNotFoundError, ValueError):
        return None


def lead_tz(facts: dict) -> tuple[str, bool]:
    """Пояс лида и признак «предположили» (тогда показываем время по Риге и так и пишем)."""
    tz = valid_tz(facts.get("timezone"))
    return (tz, False) if tz else (get_settings().meeting_tz, True)


def label(start: datetime, tz: str, lang: str) -> str:
    t = start.astimezone(ZoneInfo(tz))
    city = tz.split("/")[-1].replace("_", " ")
    if lang == "ru":
        place = {"Riga": "Риге", "Moscow": "Москве", "Kuala Lumpur": "Куала-Лумпуру", "London": "Лондону",
                 "Berlin": "Берлину", "Vilnius": "Вильнюсу", "Tallinn": "Таллину", "Warsaw": "Варшаве"}.get(city, city)
        return f"{WD['ru'][t.weekday()]}, {t.day} {MON['ru'][t.month - 1]}, {t:%H:%M} (по {place})"
    if lang == "lv":
        place = {"Riga": "Rīgas", "Moscow": "Maskavas", "London": "Londonas", "Berlin": "Berlīnes", "Vilnius": "Viļņas",
                 "Tallinn": "Tallinas", "Warsaw": "Varšavas"}.get(city)
        return f"{WD['lv'][t.weekday()]}, {t.day}. {MON['lv'][t.month - 1]}, {t:%H:%M} ({f'pēc {place} laika' if place else city})"
    return f"{WD['en'][t.weekday()]} {t.day} {MON['en'][t.month - 1]}, {t:%H:%M} ({city} time)"


def within(starts: list[datetime], tz: str, after: tuple[int, int] | None, before: tuple[int, int] | None) -> list[datetime]:
    """«После обеда», «до 12»: только слоты, которые начинаются в этом промежутке по времени лида."""
    z = ZoneInfo(tz)
    return [s for s in starts if (after or (0, 0)) <= s.astimezone(z).timetuple()[3:5] < (before or (24, 0))]


def pick(starts: list[datetime], tz: str, now: datetime, one_day: bool = False) -> list[datetime]:
    """Не больше трёх: ближайшие разные дни, около 10, 14 и 11 часов по времени лида.
    Если спросили конкретный день: начало, середина и конец свободного времени этого дня."""
    ok = sorted(s for s in starts if s >= now + MIN_NOTICE)
    if not ok:
        return []
    z = ZoneInfo(tz)
    if one_day:
        if len(ok) <= MAX_SLOTS:
            return ok
        return [ok[0], ok[len(ok) // 2], ok[-1]]
    days: dict[date, list[datetime]] = {}
    for s in ok:
        days.setdefault(s.astimezone(z).date(), []).append(s)
    out: list[datetime] = []
    for (_, slots), hour in zip(list(days.items())[:MAX_SLOTS], PREFERRED_HOURS, strict=False):
        out.append(min(slots, key=lambda s: abs(s.astimezone(z).hour * 60 + s.astimezone(z).minute - hour * 60)))
    for s in ok:  # меньше трёх дней свободно: добираем из тех же дней, не вплотную
        if len(out) >= MAX_SLOTS:
            break
        if all(abs((s - o).total_seconds()) >= 3 * 3600 for o in out):
            out.append(s)
    return sorted(out)


def _facts(db, lid: int) -> dict:
    return {f.key: f.value for f in db.query(LeadFact).filter(LeadFact.lead_id == lid)}


def _lang(facts: dict, lang: str | None) -> str:
    return lang if lang in WD else "ru"


def offered_labels(facts: dict, lang: str, now: datetime | None = None) -> list[dict]:
    """Предложенные и ещё не прошедшие слоты с номерами: модель видит их на следующем ходе."""
    now = now or datetime.now(UTC)
    tz, _ = lead_tz(facts)
    out = []
    for s in json.loads(facts.get("offered_slots") or "[]"):
        t = datetime.fromisoformat(s["start"])
        if t > now + timedelta(minutes=30):
            out.append({"slot_id": s["id"], "label": label(t, tz, lang)})
    return out


def booked(facts: dict, now: datetime | None = None) -> datetime | None:
    at = facts.get("meeting_at")
    if not at:
        return None
    t = datetime.fromisoformat(at)
    return t if t > (now or datetime.now(UTC)) else None


def _hhmm(s: str | None) -> tuple[int, int] | None:
    if not s:
        return None
    try:
        h, m = (int(x) for x in s.strip().split(":")[:2])
    except ValueError:
        return None
    return (h, m) if 0 <= h < 24 and 0 <= m < 60 else None


def offer(lead_id: int, day: str | None = None, lang: str | None = None, now: datetime | None = None,
          time: str | None = None, after: str | None = None, before: str | None = None) -> dict:
    """Найти и запомнить до трёх слотов. day = YYYY-MM-DD, если человек назвал день; time = HH:MM, если и время
    (по его поясу): если оно свободно, идёт первым. after / before = HH:MM, если назвали часть дня. Старые предложенные слоты не стираются (случай 7)."""
    now = now or datetime.now(UTC)
    with session() as db:
        lid = identity._active(db, lead_id).id
        facts = _facts(db, lid)
    lang = _lang(facts, lang)
    if facts.get("lead_type") in NOISE:
        raise MeetingDenied("not a client: no meetings")
    tz, assumed = lead_tz(facts)
    if (at := booked(facts, now)) is not None:
        return {"already_booked": label(at, tz, lang), "next": "Do not offer new times. Remind them of the "
                "booked time; to move it they can use the link in the invitation email or ask the manager."}
    start = now.date()
    if day:
        try:
            start = date.fromisoformat(day)
        except ValueError as e:
            raise MeetingDenied("day must be YYYY-MM-DD") from e
        if start < now.date():
            raise MeetingDenied("that day is in the past")
    end = start if day else start + timedelta(days=LOOKAHEAD_DAYS)
    raw = integrations.get("calendar", lead_id).free_slots(start.isoformat(), end.isoformat(), tz)
    starts = [datetime.fromisoformat(s) for s in raw]
    lo, hi = _hhmm(after), _hhmm(before)
    fitting = within(starts, tz, lo, hi) if lo or hi else starts
    chosen = pick(fitting, tz, now, one_day=bool(day))
    note = ""
    if not chosen and (lo or hi) and (chosen := pick(starts, tz, now, one_day=bool(day))):
        note = "Nothing is free in the part of the day they asked for; these are the nearest other times. Say so."
    hm = _hhmm(time) if day else None
    if hm:
        want = next((s for s in starts if s.astimezone(ZoneInfo(tz)).timetuple()[3:5] == hm
                     and s >= now + MIN_NOTICE), None)
        if want is not None:
            chosen = [want] + [c for c in chosen if c != want][:MAX_SLOTS - 1]
    if not chosen and day:  # в этот день пусто: ближайшие другие дни
        raw = integrations.get("calendar", lead_id).free_slots(start.isoformat(),
                                                      (start + timedelta(days=LOOKAHEAD_DAYS)).isoformat(), tz)
        rest = [datetime.fromisoformat(s) for s in raw]
        chosen = pick(within(rest, tz, lo, hi), tz, now) or pick(rest, tz, now)
        note = "That day is fully booked; these are the nearest other times. Say so."
    with session() as db:
        old = [s for s in json.loads(facts.get("offered_slots") or "[]")
               if datetime.fromisoformat(s["start"]) > now + timedelta(minutes=30)]
        known = {datetime.fromisoformat(s["start"]): s["id"] for s in old}
        nxt = max((int(s["id"]) for s in old), default=0)
        slots = []
        for s in chosen:  # то же время сохраняет свой номер, новое получает следующий
            if s not in known:
                nxt += 1
                known[s] = str(nxt)
            slots.append({"id": known[s], "start": s.isoformat()})
        keep = old + [s for s in slots if s["id"] not in {o["id"] for o in old}]
        identity.set_fact(db, lid, "offered_slots", json.dumps(keep[-12:]), source="meetings")
        want = json.loads(facts.get("wanted_slot") or "{}")
        if slots and want and want["start"] not in {s["start"] for s in slots}:  # спросил другое время: прежний выбор снят
            identity.set_fact(db, lid, "wanted_slot", "", source="meetings")
    if not slots:
        return {"slots": [], "next": "No free time in the next week. Say a manager will suggest a time and call "
                                     "handoff_to_manager."}
    return {"timezone": tz, "timezone_assumed": assumed, **({"note": note} if note else {}),
            "slots": [{"id": s["id"], "label": label(datetime.fromisoformat(s["start"]), tz, lang)} for s in slots],
            "next": " ".join(x for x in (note,
                "Offer these times exactly as labelled (each on its own line) and ask which suits them.",
                "Times are in Riga time; mention it and that you can show their local time if they tell their city."
                if assumed else "") if x)}


class BookingUnclear(RuntimeError):
    """Cal.com не подтвердил бронь, но мог её создать. Вторую не делаем, решает менеджер."""


def _maybe_booked(lid: int, facts: dict, now: datetime) -> datetime | None:
    """Прошлая попытка оборвалась на полпути. Время всё ещё занято: встреча, скорее всего, создана. Свободно: её нет."""
    raw = facts.get("booking_try")
    if not raw:
        return None
    start = datetime.fromisoformat(raw)
    if start <= now:
        return None
    day = start.astimezone(UTC).date().isoformat()
    free = integrations.get("calendar", lid).free_slots(day, day, "UTC")
    return None if any(datetime.fromisoformat(s) == start for s in free) else start


def invitation_notes(facts: dict, lang: str) -> str:
    """Текст внутри приглашения. Его видит и клиент, поэтому без номеров лидов и служебных слов."""
    who = ", ".join(x for x in (facts.get("company"), facts.get("niche")) if x)
    a, b = ("О компании", "Интересующий рынок") if lang == "ru" else ("About the company", "Target market")
    return ". ".join(x for x in (f"{a}: {who}" if who else "", f"{b}: {facts['market']}" if facts.get("market") else "") if x)[:500]


CHECK_EVERY = timedelta(minutes=5)   # фоновая сверка с Cal.com
CHECK_IN_CHAT = timedelta(minutes=1)  # человек пишет сейчас: сверяем чаще


def refresh(lead_id: int, now: datetime | None = None, every: timedelta = CHECK_IN_CHAT) -> str | None:
    """Сверить будущую встречу с Cal.com: клиент отменяет и переносит её по ссылке из письма, без нас.
    Возвращает cancelled | moved | None. Не дозвонились или бронь неизвестна: ничего не меняем."""
    now = now or datetime.now(UTC)
    with session() as db:
        lid = identity._active(db, lead_id).id
        facts = _facts(db, lid)
        uid, at = facts.get("meeting_uid"), booked(facts, now)
        if not uid or at is None:
            return None
        seen = facts.get("meeting_checked")
        if seen and now - datetime.fromisoformat(seen) < every:
            return None
        identity.set_fact(db, lid, "meeting_checked", now.isoformat(), source="meetings")
    cal, new_uid = integrations.get("calendar", lid), uid
    try:
        b = cal.status(uid)
        for _ in range(5):                # перенос в Cal.com = новая бронь, старая отменена со ссылкой на неё
            if not b.get("moved_to"):
                break
            new_uid = b["moved_to"]
            b = cal.status(new_uid)
    except Exception as e:  # noqa: BLE001 — сеть, n8n, Cal.com: сверим в следующий раз
        log.warning("could not check the meeting of lead %s: %s", lid, e)
        return None
    if b.get("status") in ("cancelled", "rejected"):
        what = "cancelled"
    elif b.get("status") in ("accepted", "pending") and b.get("start"):
        start = datetime.fromisoformat(b["start"])
        if start == at and new_uid == uid:
            return None
        what = "moved"
    else:
        return None
    with session() as db:
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 7_400_000_000 + lid})
        facts = _facts(db, lid)
        if facts.get("meeting_uid") != uid:   # пока ходили в Cal.com, встречу уже сменили
            return None
        if what == "cancelled":
            for k, v in (("meeting_at", ""), ("meeting_uid", ""), ("meeting_url", ""), ("meeting_cancelled", at.isoformat())):
                identity.set_fact(db, lid, k, v, source="meetings")
            from app import stages
            identity.set_fact(db, lid, "stage", stages.base_stage(_facts(db, lid))[0], source="meetings")
        else:
            tz, _ = lead_tz(facts)
            for k, v in (("meeting_at", start.astimezone(ZoneInfo(tz)).isoformat()), ("meeting_uid", new_uid),
                         ("meeting_url", b.get("meeting_url") or "")):
                identity.set_fact(db, lid, k, v, source="meetings")
        lead = db.get(Lead, lid)
        name = lead.name or facts.get("company") or ""
    tz_ = get_settings().meeting_tz
    was = label(at, tz_, "ru")
    integrations.notify_manager(
        f"Встреча отменена в Cal.com: лид #{lid} {name}, была {was}. Агент сам не напоминает, решите, писать ли клиенту."
        if what == "cancelled" else f"Встреча перенесена: лид #{lid} {name}, была {was}, теперь {label(start, tz_, 'ru')}.", lid)
    from app import crm
    try:
        crm.after_turn(lid)
    except Exception:
        log.exception("crm hook failed for lead %s", lid)
    return what


def refresh_all(now: datetime) -> int:
    """Фоновая задача: сверить все будущие встречи. Возвращает, сколько изменилось."""
    with session() as db:
        rows = db.query(LeadFact.lead_id, LeadFact.value).join(Lead, Lead.id == LeadFact.lead_id).filter(
            LeadFact.key == "meeting_at", LeadFact.value != "", Lead.status == "active").all()
    due = [lid for lid, at in rows if datetime.fromisoformat(at) > now]
    return sum(bool(refresh(lid, now, every=CHECK_EVERY)) for lid in due)


def book(lead_id: int, slot_id: str, lang: str | None = None, now: datetime | None = None) -> dict:
    """Забронировать слот из последнего предложенного списка на подтверждённую почту лида."""
    now = now or datetime.now(UTC)
    st = get_settings()
    with session() as db:
        lid = identity._active(db, lead_id).id
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 7_400_000_000 + lid})  # одна бронь за раз
        facts = _facts(db, lid)
        lang = _lang(facts, lang)
        tz, _ = lead_tz(facts)
        if facts.get("lead_type") in NOISE:
            raise MeetingDenied("not a client: no meetings")
        offered = json.loads(facts.get("offered_slots") or "[]")
        slot = next((s for s in offered if s["id"] == str(slot_id).strip()), None)
        if (at := booked(facts, now)) is not None:
            if slot and datetime.fromisoformat(slot["start"]) == at:  # повтор того же вызова
                return {"booked": True, "label": label(at, tz, lang), "already": True,
                        "meeting_url": facts.get("meeting_url") or None}
            raise MeetingDenied(f"a meeting is already booked for {label(at, tz, lang)}; no second booking. "
                                "To move it they use the link in the invitation email, or call handoff_to_manager.")
        if slot is None:
            raise MeetingDenied("pick one of the slot ids from the last calendar_free_slots result; if they want "
                                "another time, call calendar_free_slots for that day first")
        emails = identity.channels_of(db, lid).get("email") or []
        if not emails:  # запоминаем выбор: после кода бронь сделает after_email(), без модели (случай 8)
            identity.set_fact(db, lid, "wanted_slot", json.dumps(slot | {"at": now.isoformat()}), source="meetings")
            db.commit()
            raise MeetingDenied("need_verified_email: the time is remembered. Ask for their email and call "
                                "email_request_code; when they type the code, the call is booked automatically")
        lead = db.get(Lead, lid)
        name = (lead.name or facts.get("name") or facts.get("company") or "Guest")[:100]
        start = datetime.fromisoformat(slot["start"])
        if start < now + timedelta(minutes=30):
            raise MeetingDenied("that time has passed; call calendar_free_slots again")
        try:
            maybe = _maybe_booked(lid, facts, now)
        except Exception as e:
            raise BookingUnclear(f"не удалось проверить прошлую попытку брони ({type(e).__name__})") from e
        if maybe:
            raise BookingUnclear(f"встреча на {label(maybe, st.meeting_tz, 'ru')} могла уже создаться, вторую не делаю")
        with session() as own:   # отдельно и до звонка в Cal.com: метка переживёт и сбой, и перезапуск
            identity.set_fact(own, lid, "booking_try", start.isoformat(), source="meetings")
        notes = invitation_notes(facts, lang)
        with span("integration", "calendar_book", lead_id=lid, start=slot["start"]) as s:
            try:
                out = integrations.get("calendar", lid).book(start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                                                        name, emails[0], tz, lang, notes)
            except SlotTaken:
                s.status = "error"
                s.data["error"] = "slot_taken"
                taken = True
            except Exception as e:
                s.status, s.data["error"] = "error", type(e).__name__
                raise BookingUnclear(f"Cal.com не подтвердил {label(start, st.meeting_tz, 'ru')}, встреча могла "
                                     f"создаться ({str(e)[:60]})") from e
            else:
                taken = False
                s.data.update(uid=out.get("uid"))
        identity.set_fact(db, lid, "booking_try", "", source="meetings")
        if not taken:
            for k, v in (("meeting_at", start.isoformat()), ("meeting_uid", out.get("uid") or ""),
                         ("meeting_url", out.get("meeting_url") or ""), ("offered_slots", "[]"),
                         ("wanted_slot", ""), ("meeting_cancelled", ""), ("meeting_checked", now.isoformat()),
                         ("stage", "booked")):
                identity.set_fact(db, lid, k, v, source="meetings")
    if taken:
        fresh = offer(lid, lang=lang, now=now)
        return {"booked": False, "reason": "slot_taken", **fresh,
                "next": "That time was just taken. Apologise in one short sentence and offer these new times. "
                        + fresh.get("next", "")}
    when = label(start, tz, lang)
    integrations.notify_manager(f"Встреча назначена: лид #{lid} {name}, {label(start, st.meeting_tz, 'ru')}.", lid)
    at_ = emails[0]
    user, _, dom = at_.partition("@")
    return {"booked": True, "label": when, "invitation_sent_to": (user[:2] + "***@" + dom),
            "meeting_url": out.get("meeting_url"),
            "next": "Confirm the time as labelled and say the invitation with the video link was sent to their "
                    "email. Do not suggest another call."}


WANT_TTL = timedelta(hours=2)  # код живёт 15 минут, но его могли запросить ещё раз

_AFTER = {
    "booked": {"ru": "Почта подтверждена, звонок назначен: {when}. Приглашение со ссылкой на видеовстречу отправлено на {to}.",
               "en": "Your email is confirmed and the call is booked: {when}. The invitation with the video link was sent to {to}.",
               "lv": "E-pasts ir apstiprināts, zvans ir ieplānots: {when}. Ielūgums ar videotikšanās saiti nosūtīts uz {to}."},
    "already": {"ru": "Почта подтверждена. У вас уже назначен звонок: {when}. Нового не бронирую. Перенести его можно по "
                      "ссылке из приглашения или через менеджера здесь.",
                "en": "Your email is confirmed. You already have a call booked: {when}, so no second one was made. To move "
                      "it, use the link in the invitation or ask for a manager here.",
                "lv": "E-pasts ir apstiprināts. Jums jau ir ieplānots zvans: {when}, tāpēc otrs netika izveidots. Pārcelt to var "
                      "ar saiti ielūgumā vai ar menedžera palīdzību šeit."},
    "taken": {"ru": "Почта подтверждена, но это время только что заняли. Какое другое вам подходит?",
              "en": "Your email is confirmed, but that time was just taken. Which other time suits you?",
              "lv": "E-pasts ir apstiprināts, bet šis laiks tikko tika aizņemts. Kurš cits laiks Jums der?"},
    "pick": {"ru": "Почта подтверждена. Осталось выбрать время звонка: какое вам подходит?",
             "en": "Your email is confirmed. One step left: which time suits you for the call?",
             "lv": "E-pasts ir apstiprināts. Atliek izvēlēties zvana laiku: kurš Jums der?"},
    "manual": {"ru": "Почта подтверждена. Звонок пока не назначен: время подтвердит менеджер в этом разговоре.",
               "en": "Your email is confirmed. The call is not booked yet: a manager will confirm the time in this conversation.",
               "lv": "E-pasts ir apstiprināts. Zvans vēl nav ieplānots: laiku apstiprinās menedžeris šajā sarunā."},
}


def after_email(lead_id: int, lang: str, channel: str = "web", held: bool = False, now: datetime | None = None) -> dict | None:
    """Почту подтвердили: если человек ждал звонок, бронируем выбранное время и честно говорим, что вышло.
    held: разговор ведёт менеджер, поэтому сами не бронируем. None = про звонок речи не было."""
    now = now or datetime.now(UTC)
    lang = _lang({}, lang)
    with session() as db:
        lid = identity._active(db, lead_id).id
        facts = _facts(db, lid)
        fresh_offer = db.query(LeadFact).filter(LeadFact.lead_id == lid, LeadFact.key == "offered_slots",
                                                LeadFact.updated_at > now - WANT_TTL).count()
    want = json.loads(facts.get("wanted_slot") or "{}")
    if want and datetime.fromisoformat(want["at"]) < now - WANT_TTL:
        want = {}

    def answer(kind: str, slots: list[dict] = (), meeting: dict | None = None, **kw) -> dict:
        text = _AFTER[kind][lang].format(**kw)
        if slots and channel != "web":  # в виджете время показывают кнопки, в остальных каналах нужен список
            text += "\n" + "\n".join(f"- {s['label']}" for s in slots)
        return {"text": text, "slots": list(slots), "meeting": meeting}

    if booked(facts, now) is not None and refresh(lead_id, now):
        with session() as db:
            facts = _facts(db, lid)
    if (at := booked(facts, now)) is not None:
        when = label(at, lead_tz(facts)[0], lang)
        return answer("already", when=when, meeting={"label": when, "url": facts.get("meeting_url") or None})
    if not want:
        slots = [{"id": s["slot_id"], "label": s["label"]} for s in offered_labels(facts, lang, now)[-MAX_SLOTS:]]
        return answer("pick", slots) if slots and fresh_offer and not held else None
    if held:
        integrations.notify_manager(f"Лид #{lid} подтвердил почту и ждёт звонок: "
                                    f"{label(datetime.fromisoformat(want['start']), get_settings().meeting_tz, 'ru')}. "
                                    "Агент на паузе, назначьте встречу сами.", lid)
        return answer("manual")
    try:
        try:
            out = book(lid, want["id"], lang=lang, now=now)
        except MeetingDenied:             # пока вводили код, время прошло или список сменился
            out = {"booked": False, **offer(lid, lang=lang, now=now)}
    except MeetingDenied:
        return None
    except Exception as e:
        log.exception("booking after the code failed for lead %s", lid)
        integrations.notify_manager(f"Календарь недоступен для лида #{lid}: {str(e)[:150]}. Подтвердите вручную: "
                                    f"{label(datetime.fromisoformat(want['start']), get_settings().meeting_tz, 'ru')}.", lid)
        return answer("manual")
    if out.get("booked"):
        return answer("booked", when=out["label"], to=out.get("invitation_sent_to", ""),
                      meeting={"label": out["label"], "url": out.get("meeting_url")})
    slots = [{"id": s["id"], "label": s["label"]} for s in out.get("slots") or []]
    return answer("taken" if slots else "manual", slots)
