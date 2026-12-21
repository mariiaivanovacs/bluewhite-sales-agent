"""Панель: лиды, единая лента, ответ человека, предложения, почта, календарь, CRM, база знаний.

Доступ по ролям: app/auth.py и docs/panel_roles.md. Гостю открыты только /me, вход и свой лид."""

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import delete, desc, func, select
from sqlalchemy import text as sql
from sqlalchemy.dialects.postgresql import distinct_on

from app import (
    activity,
    auth,
    autopilot,
    control,
    crm,
    deals,
    guards,
    identity,
    kb,
    kb_docs,
    outbound,
    scoring,
    stats,
    tools,
)
from app.auth import panel_request, require_admin, require_manager
from app.db import session
from app.llm import BudgetExceeded
from app.models import ChannelLink, EmailMessage, Lead, LeadFact, Message
from app.settings import get_settings
from app.trace import span

log = logging.getLogger("admin")

FILTERED = {"template:vendor_spam", "template:jobseeker", "template:injection"}
STAGE_LABEL = {"contact": "Contact", "diagnosis": "Diagnosis", "qualify": "Qualifying", "solution": "Solution",
               "objections": "Objection", "book": "Ready to book", "booked": "Meeting booked", "nurture": "Nurture", "manager": "Manager",
               "follow_up": "Reminded"}
STAGE_TONE = {"book": "ok", "booked": "ok", "manager": "warn", "objections": "warn", "nurture": ""}


def audited(req: Request):
    """Журнал: кто (роль и адрес), что и когда изменил из панели, и чем кончилось. Отказы тоже пишем."""
    if req.method in ("GET", "HEAD") or req.url.path.endswith("/login"):  # вход пишется отдельно
        yield
        return
    ids = {k: int(v) for k, v in req.path_params.items() if str(v).isdigit()}
    path = req.scope["route"].path.removeprefix("/api/admin")
    with span("audit", f"{req.method} {path}", lead_id=ids.get("lead_id"), role=auth.role_of(req),
              ip=auth.client_ip(req), **{k: v for k, v in ids.items() if k != "lead_id"}):
        yield


router = APIRouter(prefix="/api/admin", dependencies=[Depends(panel_request), Depends(audited)])   # гостю тоже
staff = APIRouter(prefix="/api/admin",
                  dependencies=[Depends(panel_request), Depends(audited), Depends(require_manager)])


# ---------------------------------------------------------------- вход

class LoginIn(BaseModel):
    password: str = Field(default="", max_length=200)
    role: str | None = None


@router.get("/me")
def me(req: Request):
    return {"role": auth.role_of(req), "open": auth.open_mode(), "paused": control.paused(),
            "paused_by_server": get_settings().agent_paused}


@router.post("/login")
def login(body: LoginIn, req: Request, resp: Response):
    role = auth.login(req, resp, body.password, body.role)
    with span("admin", "login", role=role):
        return {"role": role}


@router.post("/logout")
def logout(resp: Response):
    resp.delete_cookie(auth.COOKIE)
    return {"ok": True}


def _own_lead(req: Request) -> int | None:
    """Лид гостя: тот, чей разговор идёт в виджете этого же браузера."""
    sid = req.headers.get("x-bw-session") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", sid):
        return None
    with session() as db:
        own = identity.find_lead(db, "web", sid)
        return own.id if own else None


class PauseIn(BaseModel):
    paused: bool


@router.put("/pause")
def pause_all(body: PauseIn, role: Annotated[str, Depends(require_admin)]):
    """Аварийная пауза: агент перестаёт отвечать всем."""
    with span("admin", "pause_all", paused=body.paused, role=role):
        control.put(control.PAUSE, "1" if body.paused else "0", role)
    return {"paused": control.paused()}


def _meeting(facts: dict) -> dict | None:
    from app import meetings
    if not facts.get("meeting_at"):
        return None
    at = datetime.fromisoformat(facts["meeting_at"])
    tz, _ = meetings.lead_tz(facts)
    return {"riga": meetings.label(at, "Europe/Riga", "en"), "lead": meetings.label(at, tz, "en") if tz != "Europe/Riga"
            else None, "url": facts.get("meeting_url") or None, "past": at < datetime.now(UTC)}


def _stage(facts: dict, last_route: str | None) -> tuple[str, str]:
    """Подпись этапа и её цвет для списка."""
    if last_route in FILTERED:
        return "Filtered", "danger"
    if facts.get("stage") == "booked":  # встреча назначена: важнее, чем «у менеджера»
        return STAGE_LABEL["booked"], STAGE_TONE["booked"]
    if facts.get("handoff"):
        return "Manager", "warn"
    if facts.get("stage") in STAGE_LABEL:
        return STAGE_LABEL[facts["stage"]], STAGE_TONE.get(facts["stage"], "")
    lab = facts.get("score_label")
    return ({"hot": ("Hot · qualify", "ok"), "warm": ("Warm", "")}.get(lab) or ("New", ""))


def _facts_and_channels(db, ids: list[int]) -> tuple[dict, dict]:
    """Факты и каналы сразу для всех лидов: два запроса вместо двух на каждого."""
    facts: dict[int, dict] = {i: {} for i in ids}
    channels: dict[int, dict] = {i: {} for i in ids}
    for f in db.scalars(select(LeadFact).where(LeadFact.lead_id.in_(ids))):
        facts[f.lead_id][f.key] = f.value
    for c in db.scalars(select(ChannelLink).where(ChannelLink.lead_id.in_(ids)).order_by(ChannelLink.id)):
        channels[c.lead_id].setdefault(c.channel, []).append(c.external_id)
    return facts, channels


def _edge(db, ids: list[int], *where, newest: bool = True) -> dict[int, Message]:
    """Последнее (или первое) сообщение каждого лида, подходящее под условие."""
    order = ((Message.created_at.desc(), Message.id.desc()) if newest else (Message.created_at, Message.id))
    return {m.lead_id: m for m in db.scalars(select(Message).where(Message.lead_id.in_(ids), *where)
                                             .ext(distinct_on(Message.lead_id)).order_by(Message.lead_id, *order))}


LIST_LIMIT = 300


@router.get("/leads")
def leads(req: Request):
    from app.models import Proposal
    guest = auth.role_of(req) == "guest"
    own = _own_lead(req) if guest else None
    out = []
    with session() as db:
        last_at = func.max(Message.created_at)
        stats = db.execute(select(Lead, func.count(Message.id)).join(Message, Message.lead_id == Lead.id)
                           .where(Lead.status == "active").group_by(Lead.id).order_by(last_at.desc())
                           .limit(LIST_LIMIT)).all()
        ids = [lead.id for lead, _ in stats]
        facts_by, channels_by = _facts_and_channels(db, ids)
        last_by = _edge(db, ids)
        out_by = _edge(db, ids, Message.direction == "out")
        in_by = _edge(db, ids, Message.direction == "in")
        first_by = _edge(db, ids, Message.direction == "in", newest=False)
        prop_by = dict(db.execute(select(Proposal.lead_id, Proposal.status)
                                  .where(Proposal.lead_id.in_(ids), Proposal.status != "replaced")
                                  .ext(distinct_on(Proposal.lead_id)).order_by(Proposal.lead_id, Proposal.id.desc())).all())
        for lead, n in stats:
            i, facts, last = lead.id, facts_by[lead.id], last_by[lead.id]
            stage, tone = _stage(facts, (out_by[i].meta or {}).get("route") if i in out_by else None)
            route = (last.meta or {}).get("route")
            out.append({
                "id": i, "name": lead.name or facts.get("name"), "company": facts.get("company"),
                "niche": facts.get("niche"), "market": facts.get("market"),
                "score": int(facts.get("score") or 0), "label": facts.get("score_label"),
                "channels": sorted(channels_by[i]),
                "stage": stage, "tone": tone, "duplicate_of": lead.possible_duplicate_of,
                "handoff": bool(facts.get("handoff")), "question": bool(facts.get("question")),
                "first": first_by[i].text[:80] if i in first_by else "", "last_at": last.created_at.isoformat(),
                "last": " ".join(last.text.split())[:140],
                "last_by": "lead" if last.direction == "in" else "manager" if route == "manager" else "agent",
                "last_in_at": in_by[i].created_at.isoformat() if i in in_by else None,
                "messages": n, "proposal": prop_by.get(i), "paused": lead.paused_at is not None,
                "demo": bool(lead.demo),
            })
        midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        mails_today = db.scalar(select(func.count()).select_from(EmailMessage)
                                .where(EmailMessage.created_at >= midnight))
    out.sort(key=lambda x: -x["score"])  # сортировка устойчивая: при равном скоринге свежие выше
    today = midnight.date().isoformat()
    return {"leads": [x for x in out if x["id"] == own] if guest else out, "limit": LIST_LIMIT,
            "kpi": None if guest else {
        "total": len(out), "hot": sum(x["label"] == "hot" for x in out),
        "with_manager": sum(x["stage"] == "Manager" for x in out),
        "to_approve": sum(x["proposal"] in ("pending", "failed") for x in out),
        "new_today": sum(x["last_at"][:10] == today for x in out), "emails_today": mails_today}}


@router.get("/leads/{lead_id}")
def lead(lead_id: int, req: Request):
    guest = auth.role_of(req) == "guest"
    with session() as db:
        lead = db.get(Lead, lead_id)
        if not lead or (guest and identity._active(db, lead_id).id != _own_lead(req)):
            raise HTTPException(404, "no such lead")
        lead = identity._active(db, lead_id)
        msgs = identity.thread(db, lead.id)
        facts = tools.facts_of(lead.id)
        pts, why = scoring.score(facts)
        stage, tone = _stage(facts, next(((m.meta or {}).get("route") for m in reversed(msgs)
                                          if m.direction == "out"), None))
        thread = [{"id": m.id, "channel": m.channel, "direction": m.direction, "text": m.text,
                   "at": m.created_at.isoformat(), "route": (m.meta or {}).get("route"),
                   "stage": (m.meta or {}).get("stage"), "request_id": (m.meta or {}).get("request_id"),
                   "redacted": (m.meta or {}).get("redacted") or [],
                   "filters": (m.meta or {}).get("filters") or [],
                   "delivery": (m.meta or {}).get("delivery")} for m in msgs]
        channels = identity.channels_of(db, lead.id)
        emails = [{"message_id": e.message_id, "direction": e.direction, "subject": e.subject,
                   "at": e.created_at.isoformat(), "status": e.status}
                  for e in db.scalars(select(EmailMessage).where(EmailMessage.lead_id == lead.id)
                                      .order_by(EmailMessage.created_at))]
    shown = {k: v for k, v in facts.items() if k not in ("score", "score_label")}
    shown = {k: v for k, v in shown.items() if not k.startswith("crm_")}
    out = {"id": lead.id, "name": lead.name or facts.get("name"), "facts": shown, "score": pts,
            "crm": crm.status(facts), "meeting": _meeting(facts), "proposal": _proposal(lead.id),
            "label": scoring.label(pts), "why": scoring.in_english(why), "channels": channels,
            "stage": stage, "tone": tone, "language": lead.language, "since": lead.created_at.isoformat(),
            "duplicate_of": lead.possible_duplicate_of, "thread": thread, "emails": emails,
            "paused": lead.paused_at is not None, "demo": bool(lead.demo), "call_result": deals.call_result(facts)}
    if guest:  # внутренняя кухня агентства: черновик предложения, CRM, похожие лиды
        out |= {"proposal": None, "crm": None, "duplicate_of": None, "emails": [], "call_result": None}
    return out


# ---------------------------------------------------------------- человек ведёт разговор

def _live(db, lead_id: int) -> Lead:
    if not db.get(Lead, lead_id):
        raise HTTPException(404, "no such lead")
    return identity._active(db, lead_id)


@staff.put("/leads/{lead_id}/pause")
def pause_lead(lead_id: int, body: PauseIn):
    with span("admin", "pause_lead", lead_id=lead_id, paused=body.paused), session() as db:
        lead = _live(db, lead_id)
        lead.paused_at = (lead.paused_at or func.now()) if body.paused else None
    return {"paused": body.paused}


class HumanReply(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,64}$")   # номер отправки: повтор не уйдёт дважды


@staff.post("/leads/{lead_id}/reply")
def human_reply(lead_id: int, body: HumanReply):
    """Ответ менеджера туда, где лид писал последним. Агент после этого молчит, пока его не включат."""
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Write a message first.")
    with session() as db:
        lead = _live(db, lead_id)
        lid, ch, was = lead.id, identity.reply_channel(db, lead_id), lead.paused_at
        links = identity.channels_of(db, lid)
        db.execute(sql("SELECT pg_advisory_xact_lock(:k)"), {"k": 7_700_000_000 + lid})
        msgs = identity.thread(db, lid, last=30)
        lang = guards.lang_of([m.text for m in msgs if m.direction == "in"])
        if not ch:
            raise HTTPException(409, "This lead has not written yet, there is nowhere to reply.")
        same = next((m for m in msgs if body.key and m.direction == "out" and (m.meta or {}).get("key") == body.key), None)
        if same:
            state = same.meta.get("delivery")
            if not state:
                return {"ok": True, "channel": same.channel}   # уже ушло, потерялся только ответ браузеру
            if state == "sending" and datetime.now(UTC) - same.created_at < timedelta(seconds=90):
                raise HTTPException(409, "This message is still being sent. Wait a moment.")
            raise HTTPException(424, outbound.UNSURE)
        meta = {"route": "manager"} | ({"key": body.key} if body.key else {})
        mid = identity.add_message(db, lid, ch, "out", text, created_at=datetime.now(UTC),
                                   meta=meta | ({} if ch == "web" else {"delivery": "sending"})).id
        lead.paused_at = was or func.now()  # часы базы, как у сообщений; до отправки: агент не должен ответить одновременно
    try:
        with span("admin", "human_reply", lead_id=lid, channel=ch, chars=len(text)):
            outbound.deliver(lid, ch, links, text, lang)
    except outbound.DeliveryError as e:
        with session() as db:
            m = db.get(Message, mid)
            if e.unsure:
                m.meta = meta | {"delivery": "unsure"}
            else:                # не ушло: возвращаем как было
                db.delete(m)
                identity._active(db, lid).paused_at = was
        raise HTTPException(e.status, str(e)) from e
    with session() as db:
        db.get(Message, mid).meta = meta
        db.execute(delete(LeadFact).where(LeadFact.lead_id == identity._active(db, lid).id, LeadFact.key == "question"))  # на вопрос ответили
    return {"ok": True, "channel": ch}


class PairIn(BaseModel):
    other: int | None = None   # с кем сравнивали на экране CRM; пусто = лид из пометки


def _card(db, lead: Lead) -> dict:
    facts = {f.key: f.value for f in db.scalars(select(LeadFact).where(LeadFact.lead_id == lead.id))}
    return {"id": lead.id, "facts": facts, "marked": lead.possible_duplicate_of}


@staff.post("/leads/{lead_id}/merge")
def merge_duplicate(lead_id: int, body: PairIn | None = None):
    """Менеджер подтвердил, что это один человек: всё переходит к другому лиду. Только для похожих карточек."""
    with session() as db:
        lead = _live(db, lead_id)
        other = body.other if body and body.other else lead.possible_duplicate_of
        if not other:
            raise HTTPException(409, "This lead is not marked as a possible duplicate.")
        keep = _live(db, other)
        if not deals.same(_card(db, lead), _card(db, keep)):
            raise HTTPException(409, "These two leads do not look like duplicates.")
        return {"id": identity.merge(db, keep.id, lead.id, reason="manager").id}


@staff.post("/leads/{lead_id}/not-duplicate")
def not_duplicate(lead_id: int, body: PairIn | None = None):
    """«Это разные клиенты»: запоминаем пару, чтобы пометка не вернулась из-за одинаковой компании."""
    with span("admin", "not_duplicate", lead_id=lead_id), session() as db:
        lead = _live(db, lead_id)
        other = body.other if body and body.other else lead.possible_duplicate_of
        if other:
            pair = _live(db, other)
            ids = deals.apart(_card(db, lead)["facts"]) | {pair.id}
            identity.set_fact(db, lead.id, deals.APART_KEY, ",".join(map(str, sorted(ids))), source="manager")
            if pair.possible_duplicate_of == lead.id:
                pair.possible_duplicate_of = None
            if lead.possible_duplicate_of == pair.id:
                lead.possible_duplicate_of = None
    return {"ok": True}


class CallResultIn(BaseModel):
    result: Literal["interested", "no_show", "won", "lost"]
    note: str = Field(default="", max_length=500)


@staff.put("/leads/{lead_id}/call-result")
def call_result(lead_id: int, body: CallResultIn):
    """Чем закончился прошедший звонок. Меняет этап сделки в CRM; лиду и модели итог не виден."""
    with session() as db:
        lid = _live(db, lead_id).id
        try:
            value = deals.pack_result(tools.facts_of(lid), body.result, body.note.strip())
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        identity.set_fact(db, lid, deals.RESULT_KEY, value, source="manager")
    with span("audit", "call_result", lead_id=lid, result=body.result):
        crm.after_turn(lid)
    return {"ok": True}


def _proposal(lead_id: int) -> dict | None:
    from app import proposals
    from app.models import Proposal
    with session() as db:
        p = db.scalar(select(Proposal).where(Proposal.lead_id == lead_id, Proposal.status != "replaced")
                      .order_by(desc(Proposal.id)).limit(1))
        if p is None:
            return None
        has_email = bool(identity.channels_of(db, lead_id).get("email"))
        return {"id": p.id, "status": p.status, "subject": p.subject, "body": p.body, "lang": p.lang,
                "services": [proposals.catalog()[s]["name"]["en"] for s in p.services if s in proposals.catalog()],
                "monthly_eur": p.monthly_eur, "once_eur": p.once_eur, "flags": p.flags, "edited": p.edited,
                "can_send": has_email and p.status in proposals.OPEN, "has_email": has_email,
                "decided_by": p.decided_by, "decided_at": p.decided_at.isoformat() if p.decided_at else None,
                "error": p.error, "created_at": p.created_at.isoformat()}


class ProposalEdit(BaseModel):
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=8000)


def _p_call(fn, *a):
    from app import proposals
    try:
        return fn(*a)
    except proposals.ProposalDenied as e:
        raise HTTPException(409, str(e)) from e


class ProposalNew(BaseModel):
    services: list[str] = Field(min_length=1, max_length=2)
    goal: str = Field(default="", max_length=400)


@staff.get("/services")
def services():
    from app import proposals
    return [{"key": k, "name": s["name"]["en"], "price_eur": s["price_eur"], "unit": s["unit"]}
            for k, s in proposals.catalog().items()]


@staff.post("/leads/{lead_id}/proposal")
def proposal_new(lead_id: int, body: ProposalNew):
    """Черновик по кнопке в панели. Лиду ничего не уходит, пока менеджер не отправит."""
    from app import proposals
    with session() as db:
        lid = _live(db, lead_id).id
    out = _p_call(lambda: proposals.draft(lid, body.services, body.goal, notify=False))
    return {"id": out["proposal_id"]}


TEXT_FACTS = ("name", "company", "website", "role", "niche", "market")
NUMBER_FACTS = ("budget_eur_month", "deal_size_eur", "timeline_months")
YES_NO_FACTS = ("is_b2b", "has_outbound_team")
FACT_NAMES = {"budget_eur_month": "Budget", "deal_size_eur": "Their average deal", "timeline_months": "Start"}


def _clean_fact(key: str, raw: str | None) -> str | None:
    """Проверенное значение или None (поле очистили)."""
    v = " ".join((raw or "").split())
    if not v:
        return None
    if key in NUMBER_FACTS:
        n = scoring._num(v.replace("€", ""))
        if n is None or not 0 <= n <= 100_000_000:  # nan сюда тоже не проходит
            raise HTTPException(422, f"{FACT_NAMES[key]}: enter a number, for example 2000")
        return str(int(n)) if n == int(n) else str(n)
    if key in YES_NO_FACTS:
        if v not in ("true", "false"):
            raise HTTPException(422, "Choose yes or no")
        return v
    if key == "website" and not re.fullmatch(r"(https?://)?[\w-]+(\.[\w-]+)+(:\d+)?(/\S*)?", v):
        raise HTTPException(422, "Website: enter an address like example.com")
    return v[:120 if key == "name" else 500]


class FactsIn(BaseModel):
    facts: dict[str, str | None] = Field(min_length=1, max_length=20)


@staff.put("/leads/{lead_id}/facts")
def facts_save(lead_id: int, body: FactsIn):
    """Менеджер поправил данные лида: балл пересчитывается, агент эти поля больше не меняет."""
    wrong = set(body.facts) - {*TEXT_FACTS, *NUMBER_FACTS, *YES_NO_FACTS}
    if wrong:
        raise HTTPException(422, f"cannot edit: {', '.join(sorted(wrong))}")
    new = {k: _clean_fact(k, v) for k, v in body.facts.items()}
    with session() as db:
        lead = _live(db, lead_id)
        lid = lead.id
        rows = {f.key: f for f in db.scalars(select(LeadFact).where(LeadFact.lead_id == lid))}
        old = {k: rows[k].value if k in rows else None for k in new}
        if "name" in new:
            old["name"] = lead.name or old["name"]
            lead.name = new["name"]
        changed = {k: v for k, v in new.items() if v != old[k]}
        for k, v in changed.items():
            if v is not None:
                identity.set_fact(db, lid, k, v, source="manager")
            elif k in rows:
                db.delete(rows[k])
    if changed:
        with span("audit", "facts", lead_id=lid, before={k: old[k] for k in changed}, after=changed):
            tools.lead_score(lid)
        crm.after_turn(lid)
    return {"changed": sorted(changed)}


@staff.put("/proposals/{pid}")
def proposal_save(pid: int, body: ProposalEdit):
    from app import proposals
    return _p_call(proposals.save, pid, body.subject, body.body)


@staff.post("/proposals/{pid}/send")
def proposal_send(pid: int):
    from app import proposals
    return _p_call(proposals.send, pid, "panel")


@staff.post("/proposals/{pid}/reject")
def proposal_reject(pid: int):
    from app import proposals
    return _p_call(proposals.reject, pid, "panel")


@staff.post("/leads/{lead_id}/crm-sync")
def crm_sync(lead_id: int):
    """Кнопка «Повторить» в панели: отправить лида в HubSpot сейчас, даже если данные не менялись."""
    with session() as db:
        if not db.get(Lead, lead_id):
            raise HTTPException(404, "no such lead")
    return crm.sync_lead(lead_id, force=True)


@staff.get("/mail")
def mailbox():
    with session() as db:
        rows = db.scalars(select(EmailMessage).order_by(desc(EmailMessage.created_at)).limit(200)).all()
        names = {lead.id: lead.name for lead in db.scalars(select(Lead).where(
            Lead.id.in_({r.lead_id for r in rows if r.lead_id})))}
        return {"address": get_settings().mail_alias or get_settings().mail_address or "demo-mailbox@bluewhite.demo",
                "mode": get_settings().mail_mode,
                "mails": [{"message_id": r.message_id, "direction": r.direction, "address": r.address,
                           "subject": r.subject, "body": r.body, "at": r.created_at.isoformat(),
                           "status": r.status, "simulated": r.simulated, "in_reply_to": r.in_reply_to,
                           "lead_id": r.lead_id, "lead_name": names.get(r.lead_id)} for r in rows]}


class LeadMail(BaseModel):
    sender: str = Field(min_length=3, max_length=255)
    body: str = Field(min_length=1, max_length=8000)
    subject: str | None = Field(None, max_length=300)
    in_reply_to: str | None = Field(None, max_length=300)
    authenticated: bool = True  # снять галочку = показать, что подделанное письмо отбрасывается


@staff.post("/mail/simulate")
def simulate(body: LeadMail):
    """Демо без настоящего ящика: письмо «от лида» проходит тот же разбор, что и настоящее из Gmail."""
    from channels import email as ch
    sender = body.sender.strip().lower()
    try:
        identity.normalize("email", sender)
    except identity.IdentityError as e:
        raise HTTPException(422, "not an email address") from e
    subj = body.subject
    if body.in_reply_to:
        with session() as db:
            orig = db.get(EmailMessage, body.in_reply_to)
        if orig is None:
            raise HTTPException(404, "no such email")
        subj = subj or ("Re: " + (orig.subject or "").removeprefix("Re: "))
    m = ch.fake_letter(sender, subj, body.body, body.in_reply_to, body.authenticated)
    outcome = ch.process(m, simulated=True)
    return {"outcome": outcome, "message_id": m["Message-ID"]}


# ---------------------------------------------------------------- календарь встреч (вкладка Calendar)

@staff.get("/calendar")
def calendar_week(start: str | None = None):
    """Неделя пн-пт по Риге: наши встречи из базы и свободное время из календаря (Cal.com или заглушка)."""
    from datetime import date as _date
    from datetime import timedelta as _td
    from zoneinfo import ZoneInfo

    from app import integrations, meetings
    riga = ZoneInfo(get_settings().meeting_tz)
    today = datetime.now(riga).date()
    try:
        day0 = _date.fromisoformat(start) if start else today + _td(days=(7 - today.weekday()) % 7
                                                                       if today.weekday() >= 5 else 0)
    except ValueError as e:
        raise HTTPException(400, "start must be YYYY-MM-DD") from e
    monday = day0 - _td(days=day0.weekday())
    friday = monday + _td(days=4)
    items = []
    with session() as db:
        rows = db.execute(select(LeadFact.lead_id, LeadFact.value).where(LeadFact.key == "meeting_at", LeadFact.value != "")).all()
        for lid, at_s in rows:
            lead = db.get(Lead, lid)
            if lead is None or lead.status != "active":
                continue
            at = datetime.fromisoformat(at_s)
            f = tools.facts_of(lid)
            tz, assumed = meetings.lead_tz(f)
            items.append({"lead_id": lid, "demo": bool(lead.demo), "who": f.get("company") or lead.name or f"Visitor #{lid}",
                          "name": lead.name or f.get("name"), "at": at.isoformat(),
                          "day": at.astimezone(riga).date().isoformat(), "time": at.astimezone(riga).strftime("%H:%M"),
                          "lead_time": None if assumed or tz == get_settings().meeting_tz
                          else meetings.label(at, tz, "en"),
                          "url": f.get("meeting_url") or None, "past": at < datetime.now(UTC),
                          "score": int(f.get("score") or 0)})
    items.sort(key=lambda x: x["at"])
    free, cal_error = {}, None
    try:
        for s in integrations.get("calendar").free_slots(monday.isoformat(), friday.isoformat(),
                                                         get_settings().meeting_tz):
            t = datetime.fromisoformat(s).astimezone(riga)
            free.setdefault(t.date().isoformat(), []).append(t.strftime("%H:%M"))
    except Exception as e:  # noqa: BLE001 — календарь недоступен: встречи из базы всё равно показываем
        log.warning("calendar free slots failed: %s", e)
        cal_error = "Calendar is not reachable: free time is not shown. Booked meetings come from our database."
    week = [(monday + _td(days=i)).isoformat() for i in range(5)]
    return {"week": week, "today": today.isoformat(), "tz": get_settings().meeting_tz,
            "mode": get_settings().calendar_mode, "event": f"cal.com/{get_settings().cal_username}/"
            f"{get_settings().cal_event_slug}", "meetings": [m for m in items if m["day"] in week],
            "upcoming": [m for m in items if not m["past"]][:10], "free": free, "error": cal_error}


# ---------------------------------------------------------------- воронка сделок (вкладка CRM)

PIPE = [("not_sent", "Not in CRM yet"), ("qualifiedtobuy", "Qualified to buy"),
        ("appointmentscheduled", "Appointment scheduled"), ("closedwon", "Won"), ("closedlost", "Lost"),
        ("failed", "Sync failed")]


@staff.get("/crm")
def crm_pipeline():
    """Сделки так, как они уходят в HubSpot: этап сделки, сумма, приоритет; кто не попал и почему."""
    cols = {k: [] for k, _ in PIPE}
    kept_out: dict[str, int] = {}
    cards = []
    with session() as db:
        rows = db.scalars(select(Lead).where(Lead.status == "active").order_by(desc(Lead.id))
                          .limit(LIST_LIMIT)).all()
        facts_by, channels_by = _facts_and_channels(db, [x.id for x in rows])
    for row in rows:
        lid = row.id
        payload, why, facts = crm.build(lid, (row.name, facts_by[lid], channels_by[lid]))
        if payload is None:
            key = "spam / job seekers" if why.startswith("not a client") else "score below threshold"
            kept_out[key] = kept_out.get(key, 0) + 1
            continue
        st = crm.status(facts)
        deal = payload["deal"]
        col = ("failed" if st["status"] == "failed" else "not_sent" if st["status"] != "ok"
               else deal["dealstage"])
        changed = st["status"] == "ok" and crm._fingerprint(payload) != facts.get("crm_fingerprint")
        cols.setdefault(col, []).append({
            "lead_id": lid, "dealname": deal["dealname"],
            "who": facts.get("company") or row.name or facts.get("name") or f"Visitor #{lid}",
            "person": row.name or facts.get("name"), "since": row.created_at.isoformat(),
            "channels": sorted(channels_by[lid]), "call_result": deals.call_result(facts), "amount": deal.get("amount"),
            "priority": deal["hs_priority"], "dealstage": deal["dealstage"], "score": int(facts.get("score") or 0),
            "contact": payload["contact"], "deal_id": st["deal_id"], "deal_url": st["deal_url"],
            "synced_at": st["synced_at"], "error": st["error"], "pending_changes": changed,
            "meeting": _meeting(facts)})
        if deal["dealstage"] not in deals.CLOSED:   # вернувшийся клиент не дубль своей закрытой сделки
            cards.append({"id": lid, "facts": facts, "marked": row.possible_duplicate_of})
    dups = deals.duplicates(cards)
    in_sum = [d for k in ("qualifiedtobuy", "appointmentscheduled") for d in cols[k]]
    once = deals.counted_once({d["lead_id"]: int(d["amount"] or 0) for d in in_sum}, dups)
    for d in (d for v in cols.values() for d in v):
        d["duplicates"], d["counted"] = dups.get(d["lead_id"], []), d["lead_id"] in once
    for v in cols.values():
        v.sort(key=lambda d: -d["score"])
    total = sum(int(d["amount"] or 0) for d in in_sum if d["counted"])
    return {"columns": [{"key": k, "title": t, "deals": cols[k]} for k, t in PIPE],
            "kept_out": kept_out, "mode": get_settings().crm_mode,
            "demo": not get_settings().hubspot_portal_id, "min_score": get_settings().crm_min_score,
            "pipeline_eur_month": total, "pipeline_deals": len(once), "pipeline_repeats": len(in_sum) - len(once)}


# ---------------------------------------------------------------- автономный режим (docs/autopilot.md)

@staff.get("/autopilot")
def autopilot_state():
    from jobs import digest, followups, simulator
    now = datetime.now(UTC)
    plan = [{"lead_id": lead.id, "who": tools.facts_of(lead.id).get("company") or lead.name or f"Visitor #{lead.id}",
             "demo": bool(lead.demo), "n": c.n, "at": max(c.at, now).isoformat(), "channel": c.channel}
            for lead, c in followups.planned(now)[:10]]
    return {"on": {k: autopilot.on(k) for k in autopilot.SWITCHES}, "alive": autopilot.alive(now),
            "paused": control.paused(), "telegram": get_settings().messenger_mode == "telegram",
            "digest_at": digest.next_at(now).isoformat(), "demo_at": simulator.next_slot(now).isoformat(),
            "demo_running": bool(simulator.running(now)), "planned": plan, "feed": activity.feed(now)}


@staff.get("/stats")
def stats_state(days: int = 7):
    if days not in stats.PERIODS:
        raise HTTPException(422, "days must be 7 or 30")
    return stats.stats(datetime.now(UTC), days)


class SwitchIn(BaseModel):
    name: Literal["followups", "digest", "demo"]
    on: bool


@staff.put("/autopilot")
def autopilot_switch(body: SwitchIn, role: Annotated[str, Depends(require_admin)]):
    with span("admin", "autopilot", switch=body.name, on=body.on, role=role):
        autopilot.switch(body.name, body.on, role)
    return {"on": {k: autopilot.on(k) for k in autopilot.SWITCHES}}


@staff.post("/autopilot/demo")
def autopilot_demo(role: Annotated[str, Depends(require_admin)]):
    """Прислать демо-лида сейчас, не дожидаясь ночи."""
    from jobs import simulator
    now = datetime.now(UTC)
    if not autopilot.alive(now):
        raise HTTPException(503, "The background process is not running, so nobody would write as the lead.")
    try:
        return {"id": simulator.start(now)}
    except simulator.DemoDenied as e:
        raise HTTPException(409, str(e)) from e


# ---------------------------------------------------------------- база знаний

def _kb(fn, *a):
    try:
        return fn(*a)
    except kb_docs.KbDenied as e:
        raise HTTPException(422, str(e)) from e
    except BudgetExceeded as e:
        raise HTTPException(503, "The daily AI budget is used up. Try again tomorrow.") from e


@staff.get("/kb")
def kb_list():
    return kb_docs.listing()


class GapAnswer(BaseModel):
    answer: str = Field(min_length=20, max_length=4000)


def _gap(key: str) -> dict:
    from jobs import kb_gaps
    g = next((g for g in kb_gaps.find(datetime.now(UTC)) if g["key"] == key), None)
    if not g:
        raise HTTPException(404, "This question is already closed.")
    return g


@staff.get("/kb/gaps")
def kb_gaps_list():
    """Вопросы лидов за неделю, на которые в базе ничего не нашлось."""
    from jobs import kb_gaps
    return {"gaps": kb_gaps.find(datetime.now(UTC))[:20]}


@staff.post("/kb/gaps/{key}/answer")
def kb_gap_answer(key: str, body: GapAnswer, req: Request):
    from jobs import kb_gaps
    return _kb(kb_gaps.answer, key, _gap(key)["topic"], body.answer.strip(), auth.role_of(req))


@staff.post("/kb/gaps/{key}/dismiss")
def kb_gap_dismiss(key: str, req: Request):
    from jobs import kb_gaps
    _gap(key)
    kb_gaps.close(key, auth.role_of(req))
    return {"ok": True}


@staff.get("/kb/search")
def kb_try(q: Annotated[str, Query(min_length=2, max_length=300)]):
    """Проверка «что найдёт агент»: тот же поиск и та же маска цен."""
    return {"hits": _kb(kb.search, q)}


@staff.post("/kb/file")
async def kb_file(req: Request, name: Annotated[str, Query(min_length=1, max_length=300)]):
    data = bytearray()
    async for part in req.stream():
        data += part
        if len(data) > kb_docs.MAX_BYTES:
            raise HTTPException(413, "The file is larger than 10 MB.")
    return await run_in_threadpool(_kb, kb_docs.add_file, name, bytes(data))


class KbUrl(BaseModel):
    url: str = Field(min_length=8, max_length=500)


@staff.post("/kb/url")
def kb_url(body: KbUrl):
    return _kb(kb_docs.add_url, body.url)


@staff.get("/kb/{doc_id}/chunks")
def kb_chunks(doc_id: int):
    return {"chunks": _kb(kb_docs.chunks_of, doc_id)}


class KbVerified(BaseModel):
    verified: bool


@staff.put("/kb/{doc_id}/verified")
def kb_verified(doc_id: int, body: KbVerified):
    _kb(kb_docs.set_verified, doc_id, body.verified)
    return {"verified": body.verified}


@staff.delete("/kb/{doc_id}")
def kb_delete(doc_id: int):
    _kb(kb_docs.remove, doc_id)
    return {"ok": True}
