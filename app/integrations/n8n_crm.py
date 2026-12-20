"""HubSpot через сценарий n8n. Ключ HubSpot живёт только в n8n; отсюда уходит подписанный запрос.

Подпись: HMAC-SHA256(секрет, "<время>.<payload_b64>"). payload_b64 — base64 от JSON, поэтому n8n проверяет
ровно те байты, что мы подписали, без пересборки JSON.
"""

import base64
import hashlib
import hmac
import json
import time

import httpx

from app.settings import Settings

PATH = "/webhook/bw-crm"


class CRMError(RuntimeError):
    """Понятная причина сбоя: показывается менеджеру на карточке лида."""


class StaleId(CRMError):
    """Сохранённый id контакта или сделки в HubSpot больше не существует (удалили в HubSpot)."""

    def __init__(self, what: str) -> None:
        self.what = what
        super().__init__(f"{what} was deleted in HubSpot")


def sign(secret: str, ts: str, payload_b64: str) -> str:
    return hmac.new(secret.encode(), f"{ts}.{payload_b64}".encode(), hashlib.sha256).hexdigest()


def envelope(secret: str, payload: dict, now: int | None = None) -> tuple[dict, dict]:
    """Вернуть (тело запроса, заголовки)."""
    ts = str(now if now is not None else int(time.time()))
    b64 = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
    return {"payload_b64": b64}, {"X-BW-Timestamp": ts, "X-BW-Signature": sign(secret, ts, b64)}


class N8nCRM:
    def __init__(self, st: Settings) -> None:
        if not st.n8n_webhook_secret:
            raise RuntimeError("N8N_WEBHOOK_SECRET is not set: refusing to call n8n unsigned")
        self.url = st.n8n_url.rstrip("/") + PATH
        self.secret = st.n8n_webhook_secret

    def sync(self, payload: dict) -> dict:
        body, headers = envelope(self.secret, payload)
        try:
            r = httpx.post(self.url, json=body, headers=headers, timeout=20)
        except httpx.HTTPError as e:
            raise CRMError(f"n8n is not reachable ({type(e).__name__})") from e
        if r.status_code == 401:
            raise CRMError("n8n rejected the signature: N8N_WEBHOOK_SECRET differs between api and n8n")
        if r.status_code == 409 and (r.json() or {}).get("error") == "stale_id":
            raise StaleId(r.json().get("stale", ""))
        if r.status_code == 404:
            raise CRMError("n8n workflow is off: run scripts/setup_n8n.sh")
        if r.status_code >= 400:
            raise CRMError(f"HubSpot write failed in n8n (HTTP {r.status_code}); details in n8n → Executions")
        out = r.json()
        if not out.get("deal_id"):
            raise CRMError(f"n8n answered without deal_id: {str(out)[:200]}")
        return out
