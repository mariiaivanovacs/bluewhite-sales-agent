"""Панель менеджера: лиды, единая лента и демо-ящик почты. Только чтение + «ответить как лид» для демо.

Доступ: если задан ADMIN_PASSWORD — HTTP Basic (любой логин, этот пароль); если не задан — панель открыта
(локально API слушает только 127.0.0.1, на стенде сверху ещё пароль Caddy).
"""

import logging
import secrets
from datetime import UTC, datetime
from email.message import EmailMessage as Mime
from email.utils import make_msgid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select

from app import crm, identity, scoring, tools
from app.db import session
from app.models import ChannelLink, EmailMessage, Lead, LeadFact, Message
from app.settings import get_settings

log = logging.getLogger("admin")

_basic = HTTPBasic(auto_error=False)
FILTERED = {"template:vendor_spam", "template:jobseeker", "template:injection"}
STAGE_LABEL = {"contact": "Contact", "diagnosis": "Diagnosis", "qualify": "Qualifying", "solution": "Solution",
               "objections": "Objection", "book": "Ready to book", "booked": "Meeting booked", "nurture": "Nurture", "manager": "Manager",
               "follow_up": "Follow-up"}
STAGE_TONE = {"book": "ok", "booked": "ok", "manager": "warn", "objections": "warn", "nurture": ""}


def require_manager(cred: Annotated[HTTPBasicCredentials | None, Depends(_basic)]) -> str:
    pw = get_settings().admin_password
    if not pw:
        return "manager"
    if cred is None or not secrets.compare_digest(cred.password.encode(), pw.encode()):
        raise HTTPException(401, "auth required", headers={"WWW-Authenticate": 'Basic realm="BlueWhite panel"'})
    return cred.username or "manager"


router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_manager)])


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


@router.get("/leads")
def leads():
    with session() as db:
        rows = db.scalars(select(Lead).where(Lead.status == "active").order_by(desc(Lead.id)).limit(300)).all()
        out = []
        for lead in rows:
            last = db.scalar(select(Message).where(Message.lead_id == lead.id)
                             .order_by(desc(Message.created_at), desc(Message.id)).limit(1))
            if last is None:
                continue
            last_out = db.scalar(select(Message).where(Message.lead_id == lead.id, Message.direction == "out")
                                 .order_by(desc(Message.created_at), desc(Message.id)).limit(1))
            facts = tools.facts_of(lead.id)
            first_in = db.scalar(select(Message.text).where(Message.lead_id == lead.id, Message.direction == "in")
                                 .order_by(Message.created_at, Message.id).limit(1))
            stage, tone = _stage(facts, (last_out.meta or {}).get("route") if last_out else None)
            from app.models import Proposal
            prop = db.scalar(select(Proposal.status).where(Proposal.lead_id == lead.id, Proposal.status != "replaced")
                             .order_by(desc(Proposal.id)).limit(1))
            out.append({
                "id": lead.id, "name": lead.name or facts.get("name"), "company": facts.get("company"),
                "niche": facts.get("niche"), "market": facts.get("market"),
                "score": int(facts.get("score") or 0), "label": facts.get("score_label"),
                "channels": sorted({c for c in db.scalars(select(ChannelLink.channel)
                                                         .where(ChannelLink.lead_id == lead.id))}),
                "stage": stage, "tone": tone, "duplicate_of": lead.possible_duplicate_of,
                "first": (first_in or "")[:80], "last_at": last.created_at.isoformat(),
                "messages": db.scalar(select(func.count()).select_from(Message).where(Message.lead_id == lead.id)),
                "proposal": prop,
            })
    out.sort(key=lambda x: x["last_at"], reverse=True)
    out.sort(key=lambda x: -x["score"])  # сортировка устойчивая: при равном скоринге свежие выше
    today = datetime.now(UTC).date().isoformat()
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    with session() as db:
        mails_today = db.scalar(select(func.count()).select_from(EmailMessage)
                                .where(EmailMessage.created_at >= midnight))
    return {"leads": out, "kpi": {
        "total": len(out), "hot": sum(x["label"] == "hot" for x in out),
        "with_manager": sum(x["stage"] == "Manager" for x in out),
        "to_approve": sum(x["proposal"] in ("pending", "failed") for x in out),
        "new_today": sum(x["last_at"][:10] == today for x in out), "emails_today": mails_today}}


@router.get("/leads/{lead_id}")
def lead(lead_id: int):
    with session() as db:
        lead = db.get(Lead, lead_id)
        if not lead:
            raise HTTPException(404, "no such lead")
        lead = identity._active(db, lead_id)
        msgs = identity.thread(db, lead.id)
        facts = tools.facts_of(lead.id)
        pts, why = scoring.score(facts)
        thread = [{"id": m.id, "channel": m.channel, "direction": m.direction, "text": m.text,
                   "at": m.created_at.isoformat(), "route": (m.meta or {}).get("route"),
                   "stage": (m.meta or {}).get("stage"), "request_id": (m.meta or {}).get("request_id"),
                   "redacted": (m.meta or {}).get("redacted") or [],
                   "filters": (m.meta or {}).get("filters") or []} for m in msgs]
        channels = identity.channels_of(db, lead.id)
        emails = [{"message_id": e.message_id, "direction": e.direction, "subject": e.subject,
                   "at": e.created_at.isoformat(), "status": e.status}
                  for e in db.scalars(select(EmailMessage).where(EmailMessage.lead_id == lead.id)
                                      .order_by(EmailMessage.created_at))]
    shown = {k: v for k, v in facts.items() if k not in ("score", "score_label")}
    shown = {k: v for k, v in shown.items() if not k.startswith("crm_")}
    return {"id": lead.id, "name": lead.name or facts.get("name"), "facts": shown, "score": pts,
            "crm": crm.status(facts), "meeting": _meeting(facts), "proposal": _proposal(lead.id),
            "label": scoring.label(pts), "why": why, "channels": channels,
            "duplicate_of": lead.possible_duplicate_of, "thread": thread, "emails": emails}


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


@router.put("/proposals/{pid}")
def proposal_save(pid: int, body: ProposalEdit):
    from app import proposals
    return _p_call(proposals.save, pid, body.subject, body.body)


@router.post("/proposals/{pid}/send")
def proposal_send(pid: int):
    from app import proposals
    return _p_call(proposals.send, pid, "panel")


@router.post("/proposals/{pid}/reject")
def proposal_reject(pid: int):
    from app import proposals
    return _p_call(proposals.reject, pid, "panel")


@router.post("/leads/{lead_id}/crm-sync")
def crm_sync(lead_id: int):
    """Кнопка «Повторить» в панели: отправить лида в HubSpot сейчас, даже если данные не менялись."""
    with session() as db:
        if not db.get(Lead, lead_id):
            raise HTTPException(404, "no such lead")
    return crm.sync_lead(lead_id, force=True)


@router.get("/mail")
def mailbox():
    with session() as db:
        rows = db.scalars(select(EmailMessage).order_by(desc(EmailMessage.created_at)).limit(200)).all()
        names = {lead.id: lead.name for lead in db.scalars(select(Lead).where(
            Lead.id.in_({r.lead_id for r in rows if r.lead_id})))}
        return {"address": get_settings().mail_address or "demo-mailbox@bluewhite.demo",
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


@router.post("/mail/simulate")
def simulate(body: LeadMail):
    """Демо без настоящего ящика: письмо «от лида» проходит тот же разбор, что и настоящее из Gmail."""
    from channels import email as ch
    sender = body.sender.strip().lower()
    try:
        identity.normalize("email", sender)
    except identity.IdentityError as e:
        raise HTTPException(422, "not an email address") from e
    m = Mime()
    m["From"] = sender
    m["To"] = get_settings().mail_address or "demo-mailbox@bluewhite.demo"
    subj = body.subject
    if body.in_reply_to:
        with session() as db:
            orig = db.get(EmailMessage, body.in_reply_to)
        if orig is None:
            raise HTTPException(404, "no such email")
        subj = subj or ("Re: " + (orig.subject or "").removeprefix("Re: "))
        m["In-Reply-To"] = body.in_reply_to
        m["References"] = body.in_reply_to
    m["Subject"] = subj or "(no subject)"
    m["Message-ID"] = make_msgid(domain=sender.split("@")[1])
    dom = sender.split("@")[1]
    verdict = "pass" if body.authenticated else "fail"
    m["Authentication-Results"] = f"demo; dkim={verdict} header.i=@{dom}; spf={verdict} smtp.mailfrom={dom}"
    m.set_content(body.body)
    outcome = ch.process(m, simulated=True)
    return {"outcome": outcome, "message_id": m["Message-ID"]}


# ---------------------------------------------------------------- календарь встреч (вкладка Calendar)

@router.get("/calendar")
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
        rows = db.execute(select(LeadFact.lead_id, LeadFact.value).where(LeadFact.key == "meeting_at")).all()
        for lid, at_s in rows:
            lead = db.get(Lead, lid)
            if lead is None or lead.status != "active":
                continue
            at = datetime.fromisoformat(at_s)
            f = tools.facts_of(lid)
            tz, assumed = meetings.lead_tz(f)
            items.append({"lead_id": lid, "who": f.get("company") or lead.name or f"Visitor #{lid}",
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
        ("appointmentscheduled", "Appointment scheduled"), ("failed", "Sync failed")]


@router.get("/crm")
def crm_pipeline():
    """Сделки так, как они уходят в HubSpot: этап сделки, сумма, приоритет; кто не попал и почему."""
    cols = {k: [] for k, _ in PIPE}
    kept_out: dict[str, int] = {}
    with session() as db:
        ids = db.scalars(select(Lead.id).where(Lead.status == "active").order_by(desc(Lead.id)).limit(300)).all()
    for lid in ids:
        payload, why, facts = crm.build(lid)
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
            "lead_id": lid, "dealname": deal["dealname"], "amount": deal.get("amount"),
            "priority": deal["hs_priority"], "dealstage": deal["dealstage"], "score": int(facts.get("score") or 0),
            "contact": payload["contact"], "deal_id": st["deal_id"], "deal_url": st["deal_url"],
            "synced_at": st["synced_at"], "error": st["error"], "pending_changes": changed,
            "meeting": _meeting(facts)})
    for v in cols.values():
        v.sort(key=lambda d: -d["score"])
    total = sum(int(d["amount"] or 0) for k in ("qualifiedtobuy", "appointmentscheduled") for d in cols[k])
    return {"columns": [{"key": k, "title": t, "deals": cols[k]} for k, t in PIPE],
            "kept_out": kept_out, "mode": get_settings().crm_mode, "min_score": get_settings().crm_min_score,
            "pipeline_eur_month": total}
