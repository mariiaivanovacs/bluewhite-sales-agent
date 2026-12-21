"""Cal.com через сценарий n8n (`n8n/calendar.json`). Тот же подписанный вебхук, что у CRM."""

import httpx

from app.integrations.base import SlotTaken
from app.integrations.n8n_crm import CRMError, envelope
from app.settings import Settings

PATH = "/webhook/bw-calendar"


class N8nCalendar:
    def __init__(self, st: Settings) -> None:
        if not st.n8n_webhook_secret:
            raise RuntimeError("N8N_WEBHOOK_SECRET is not set: refusing to call n8n unsigned")
        self.url = st.n8n_url.rstrip("/") + PATH
        self.secret = st.n8n_webhook_secret
        self.event = {"username": st.cal_username, "eventTypeSlug": st.cal_event_slug}

    def _post(self, payload: dict, timeout: float = 25) -> dict:
        body, headers = envelope(self.secret, payload)
        try:
            r = httpx.post(self.url, json=body, headers=headers, timeout=timeout)
        except httpx.HTTPError as e:
            raise CRMError(f"n8n is not reachable ({type(e).__name__})") from e
        if r.status_code == 401:
            raise CRMError("n8n rejected the signature: N8N_WEBHOOK_SECRET differs between api and n8n")
        if r.status_code == 404:
            raise CRMError("n8n calendar workflow is off: run scripts/setup_n8n.sh")
        if r.status_code == 409:
            raise SlotTaken(r.json().get("message", "slot is no longer available"))
        if r.status_code >= 400:
            raise CRMError(f"Cal.com request failed in n8n (HTTP {r.status_code}); details in n8n → Executions")
        return r.json()

    def free_slots(self, start: str, end: str, tz: str) -> list[str]:
        out = self._post({"action": "slots", **self.event, "start": start, "end": end, "timeZone": tz})
        return [s for s in out.get("slots", []) if isinstance(s, str)]

    def status(self, uid: str) -> dict:
        """{status, start, meeting_url, moved_to}: что сейчас с бронью в Cal.com. Ключ не нужен."""
        return self._post({"action": "status", "uid": uid}, timeout=8)

    def book(self, start: str, name: str, email: str, tz: str, lang: str, notes: str) -> dict:
        out = self._post({"action": "book", **self.event, "start": start,
                          "attendee": {"name": name, "email": email, "timeZone": tz, "language": "ru" if lang == "ru" else "en"},
                          "notes": notes})
        if not out.get("uid"):
            raise CRMError(f"Cal.com answered without booking uid: {str(out)[:200]}")
        return out
