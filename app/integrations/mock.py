"""Заглушки: ничего не уходит наружу, всё записывается в .calls для проверок в тестах."""

import itertools
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.integrations.base import SlotTaken

_ids = itertools.count(1)
_RUN = uuid.uuid4().hex[:4] + "-"  # после перезапуска номера не повторяются


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def _rec(self, _op: str, **kw) -> None:
        self.calls.append((_op, kw))


class MockCRM(_Recorder):
    """Ведёт себя как сценарий n8n: по id обновляет, без id создаёт; email не даёт создать второй контакт."""

    def __init__(self) -> None:
        super().__init__()
        self.contacts: dict[str, dict] = {}
        self.deals: dict[str, dict] = {}
        self.notes: list[dict] = []
        self.fail_next = 0  # тесты: сколько следующих вызовов упадут

    def sync(self, payload: dict) -> dict:
        self._rec("sync", payload=payload)
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("mock CRM is down")
        from app.integrations.n8n_crm import StaleId
        if payload.get("contact_id") and payload["contact_id"] not in self.contacts:
            raise StaleId("contact")
        if payload.get("deal_id") and payload["deal_id"] not in self.deals:
            raise StaleId("deal")
        c = payload["contact"]
        cid = payload.get("contact_id") or next(
            (k for k, v in self.contacts.items() if c.get("email") and v.get("email") == c["email"]), None) \
            or f"mock-contact-{_RUN}{next(_ids)}"
        self.contacts.setdefault(cid, {}).update(c)
        did = payload.get("deal_id") or f"mock-deal-{_RUN}{next(_ids)}"
        self.deals.setdefault(did, {"contact_id": cid}).update(payload["deal"])
        nid = None
        if payload.get("note"):
            nid = f"mock-note-{_RUN}{next(_ids)}"
            self.notes.append({"id": nid, "deal_id": did, "text": payload["note"]})
        return {"contact_id": cid, "deal_id": did, "note_id": nid}


class MockCalendar(_Recorder):
    """Как встреча в Cal.com: пн-пт 9:00-17:00 по Риге, каждые 30 минут; занятое не отдаётся."""

    def __init__(self) -> None:
        super().__init__()
        self.bookings: dict[str, dict] = {}
        self.fail_next = 0
        self.lose_answer = 0           # тесты: бронь создана, но ответ не дошёл
        self.taken: set[str] = set()   # тесты: время, которое «занял кто-то другой»

    def _busy(self) -> set[datetime]:
        return {datetime.fromisoformat(b["start"]) for b in self.bookings.values()} | {
            datetime.fromisoformat(s) for s in self.taken}

    def free_slots(self, start: str, end: str, tz: str) -> list[str]:
        self._rec("free_slots", start=start, end=end, tz=tz)
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("mock calendar is down")
        riga, out = ZoneInfo("Europe/Riga"), []
        day, last = date.fromisoformat(start), date.fromisoformat(end)
        busy = self._busy()
        while day <= last:
            if day.weekday() < 5:
                for i in range(16):
                    t = datetime.combine(day, time(9), riga) + timedelta(minutes=30 * i)
                    if t > datetime.now(UTC) and t not in busy:
                        out.append(t.astimezone(ZoneInfo(tz)).isoformat())
            day += timedelta(days=1)
        return out

    def book(self, start: str, name: str, email: str, tz: str, lang: str, notes: str) -> dict:
        self._rec("book", start=start, name=name, email=email, tz=tz, lang=lang, notes=notes)
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("mock calendar is down")
        if datetime.fromisoformat(start) in self._busy():
            raise SlotTaken(start)
        uid = f"mock-booking-{next(_ids)}"
        self.bookings[uid] = {"start": start, "email": email, "name": name}
        if self.lose_answer:
            self.lose_answer -= 1
            raise TimeoutError("mock calendar: no answer")
        return {"uid": uid, "start": start, "meeting_url": f"https://cal.example/video/{uid}"}

    def status(self, uid: str) -> dict:
        self._rec("status", uid=uid)
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("mock calendar is down")
        b = self.bookings.get(uid)      # после перезапуска или в другом процессе брони нет: «не знаем», а не «отменена»
        if not b:
            return {"status": "unknown"}
        return {"status": b.get("status", "accepted"), "start": b["start"], "moved_to": b.get("moved_to"),
                "meeting_url": f"https://cal.example/video/{uid}"}


class MockMailer(_Recorder):
    def __init__(self) -> None:
        super().__init__()
        self.inbox: list = []  # письма, которые «пришли» (тесты кладут сюда email.message.Message)

    def send(self, to: str, subject: str, body: str, thread_id: str | None = None,
             reply_to_ids: list[str] | None = None, html: str | None = None) -> dict:
        self._rec("send", to=to, subject=subject, body=body, thread_id=thread_id, reply_to_ids=reply_to_ids, html=html)
        return {"message_id": f"<mock-{uuid.uuid4().hex}@bw.test>", "thread_id": thread_id}  # уникально и после перезапуска

    def fetch_unseen(self, limit: int = 20) -> list:
        return self.inbox[:limit]

    def mark_seen(self, messages: list) -> None:
        self.inbox = [m for m in self.inbox if not any(m is x for x in messages)]


class MockMessenger(_Recorder):
    def send(self, chat_id: str, text: str, buttons: list[tuple[str, str]] | None = None) -> dict:
        self._rec("send", chat_id=chat_id, text=text, buttons=buttons)
        return {"ok": True}
