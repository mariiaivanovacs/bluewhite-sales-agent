import json
import re
from datetime import timedelta

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import text

from app import admin, agent, control, identity, inside, live, seller, tools
from app.auth import client_ip
from app.db import session
from app.llm import spent_today
from app.models import LeadFact
from app.ratelimit import hit
from app.settings import ROOT, get_settings

app = FastAPI(title="BlueWhite Sales Agent", lifespan=live.lifespan)
WEB = ROOT / "web"
SID = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
app.include_router(admin.router)
app.include_router(admin.staff)
app.include_router(live.router)
app.include_router(inside.router)
app.mount("/static", StaticFiles(directory=ROOT / "design"), name="static")


@app.get("/health")
def health():
    st = get_settings()
    with session() as db:
        db.execute(text("select 1"))
    return {"ok": True, "integrations": st.integrations_mode, "spent_today_usd": round(spent_today(), 4),
            "daily_limit_usd": st.llm_daily_spend_limit_usd, "paused": control.paused()}


# ---------------------------------------------------------------- веб-виджет

class ChatIn(BaseModel):
    session_id: str = Field(min_length=16, max_length=64)
    text: str = Field(max_length=20000)
    key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,64}$")   # номер отправки: повтор не двоит сообщение


def _sid(v: str) -> str:
    if not SID.match(v):
        raise HTTPException(422, "bad session_id")
    return v


@app.post("/api/chat")
def chat(body: ChatIn, req: Request, resp: Response):
    r = agent.handle("web", _sid(body.session_id), body.text, ip=client_ip(req), key=body.key)
    resp.headers["X-Request-ID"] = r.request_id or ""
    return {"reply": r.text, "lang": r.lang, "sources": r.sources, "request_id": r.request_id,
            "slots": r.slots, "meeting": r.meeting, "ids": r.message_ids, "human": _human(r.lead_id)}


def _human(lead_id: int | None) -> bool:
    """Разговор ведёт менеджер: виджет меняет подпись в шапке."""
    return bool(lead_id and agent._held_since(lead_id))


class HandoffIn(BaseModel):
    session_id: str


@app.post("/api/handoff/telegram")
def handoff_telegram(body: HandoffIn):
    """Одноразовая ссылка t.me/<бот>?start=<токен>: тот же разговор продолжится в Telegram."""
    sid = _sid(body.session_id)
    with session() as db:
        lead = identity.find_lead(db, "web", sid)
    if not lead:
        raise HTTPException(404, "no conversation yet")
    if not hit(f"handoff:{lead.id}", 5, timedelta(minutes=10)):
        raise HTTPException(429, "too many links")
    try:
        out = tools.channel_handoff_link(lead.id, "telegram")
    except tools.ToolDenied as e:
        raise HTTPException(503, str(e)) from e
    return out


class HistoryIn(BaseModel):
    session_id: str


@app.post("/api/history")
def history(body: HistoryIn):
    """POST, а не GET: номер разговора открывает переписку, поэтому в адрес и в журналы прокси он попадать не должен."""
    with session() as db:
        lead = identity.find_lead(db, "web", _sid(body.session_id))
        if not lead:
            return {"messages": [], "human": False}
        url = next((f.value for f in db.query(LeadFact).filter(LeadFact.lead_id == lead.id, LeadFact.key == "meeting_url")), "")
        at = next((f.value for f in db.query(LeadFact).filter(LeadFact.lead_id == lead.id, LeadFact.key == "meeting_at")), "")

        def card(m):  # встречу отменили или перенесли: старая карточка не должна обещать её дальше
            c = (m.meta or {}).get("meeting")
            return c and c | {"off": not at or bool(c.get("url")) and c["url"] != url}
        return {"human": lead.paused_at is not None, "messages": [{"id": m.id, "by": "manager" if (m.meta or {}).get("route") == "manager" else "agent",
                              "greeting": (m.meta or {}).get("route") == "template:greeting",
                              "direction": m.direction, "channel": m.channel, "text": m.text,
                              "at": m.created_at.isoformat(), "key": (m.meta or {}).get("key"), "slots": (m.meta or {}).get("slots") or [],
                              "meeting": card(m)}
                             for m in identity.thread(db, lead.id, last=50)
                             if (m.meta or {}).get("route") != "proposal" and (m.meta or {}).get("delivery") != "sending"]}  # письмо целиком в почте, в чате выжимка


@app.get("/widget.js")
def widget_js():
    head = {"Cache-Control": "no-cache"}
    if not (own := seller.conf()):
        return FileResponse(WEB / "widget.js", media_type="application/javascript", headers=head)
    texts = {lng: w | {"greeting": own["templates"]["greeting"][lng]} for lng, w in own["widget"].items()}
    js = (WEB / "widget.js").read_text().replace("  }[LANG];\n", f"  }}[LANG];\n  Object.assign(T, {json.dumps(texts, ensure_ascii=False)}[LANG]);\n", 1)
    for old, new in (("Demo by Maria Ivanova, not an official Blue White product", own["brand_en"]), (">BW<", ">Н<"),
                     (".tg[hidden]{display:none}", ".tg{display:none!important}")):   # своего Telegram-бота у этого продавца пока нет
        js = js.replace(old, new)
    return Response(js,
                    media_type="application/javascript", headers=head)


@app.get("/console")
def console():  # сама страница без данных; данные отдаёт /api/admin по роли
    return FileResponse(WEB / "console.html", headers={"X-Robots-Tag": "noindex", "Cache-Control": "no-cache"})


@app.get("/demo")
def demo():
    return FileResponse(WEB / ("automation.html" if seller.conf() else "demo.html"), headers={"X-Robots-Tag": "noindex", "Cache-Control": "no-cache"})
