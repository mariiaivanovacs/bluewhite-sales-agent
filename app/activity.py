"""Лента «пока вы читали»: что агент сделал сам, по лидам и по времени. Собирается из трассы, отдельно не хранится."""

from datetime import datetime, timedelta

from sqlalchemy import func, select

from app import meetings
from app.db import session
from app.models import Lead, LeadFact, Message, Proposal, Trace
from app.settings import get_settings

CH = {"web": "the web chat", "telegram": "Telegram", "email": "email"}
FILTERS = {"template:vendor_spam": "Recognised a seller, not a client: polite refusal",
           "template:jobseeker": "Recognised a job seeker: sent to the vacancies",
           "template:injection": "Blocked an attempt to change its instructions"}
HUMAN = {"POST /leads/{lead_id}/reply", "PUT /leads/{lead_id}/pause", "PUT /leads/{lead_id}/facts",
         "POST /leads/{lead_id}/proposal", "POST /proposals/{pid}/send", "PUT /proposals/{pid}", "human_reply", "pause_lead"}


def _secs(ms: int) -> str:
    return "under a second" if ms < 1000 else f"{round(ms / 1000)} s"


def feed(now: datetime, hours: int = 24, limit: int = 30) -> dict:
    since = now - timedelta(hours=hours)
    with session() as db:
        traces = list(db.scalars(select(Trace).where(
            Trace.created_at > since, Trace.kind.in_(("agent", "integration", "job", "audit", "admin")),
            Trace.name != "stage").order_by(Trace.id).limit(5000)))
        ids = {t.lead_id for t in traces if t.lead_id and t.kind not in ("audit", "admin")}
        leads = {x.id: x for x in db.scalars(select(Lead).where(Lead.id.in_(ids), Lead.status == "active"))}
        facts: dict[int, dict[str, LeadFact]] = {i: {} for i in leads}
        for f in db.scalars(select(LeadFact).where(LeadFact.lead_id.in_(leads))):
            facts[f.lead_id][f.key] = f
        props = list(db.scalars(select(Proposal).where(Proposal.lead_id.in_(leads), Proposal.created_at > since,
                                                       Proposal.status != "replaced")))
        wrote = dict(db.execute(select(Message.lead_id, func.count()).where(
            Message.lead_id.in_(leads), Message.direction == "in", Message.created_at > since)
            .group_by(Message.lead_id)).all())
    steps: dict[int, list] = {i: [] for i in leads}
    touched: set[int] = set()
    speed, jobs = [], []

    def add(i: int, at: datetime, what: str, tone: str = "") -> None:
        steps[i].append({"at": at.isoformat(), "text": what, "tone": tone})

    first: set[int] = set()
    real_crm = get_settings().crm_mode == "n8n"
    for t in traces:
        d, i = t.data or {}, t.lead_id
        if t.kind == "job" and not i:
            if t.name == "digest" and t.status == "ok":
                jobs.append({"at": t.created_at.isoformat(), "text": "Sent the morning digest to the manager", "tone": ""})
            elif t.status == "error":
                jobs.append({"at": t.created_at.isoformat(), "tone": "bad",
                             "text": f"A background task failed: {t.name.removesuffix('_failed')}. It will be tried again."})
            continue
        if i not in steps:
            continue
        if t.kind in ("audit", "admin"):
            if t.name in HUMAN and t.status == "ok":
                touched.add(i)
        elif t.kind == "agent" and t.name == "turn":
            if d.get("route") in FILTERS:
                add(i, t.created_at, FILTERS[d["route"]])
            elif d.get("route") == "agent":
                speed.append(t.latency_ms or 0)
                if i not in first:
                    first.add(i)
                    new = leads[i].created_at > since
                    add(i, t.created_at - timedelta(milliseconds=t.latency_ms or 0), f"{'New lead' if new else 'Wrote again'} in {CH.get(t.channel, t.channel)}: "
                                         f"answered in {_secs(t.latency_ms or 0)}")
        elif t.name == "crm_sync":
            if t.status != "ok":
                add(i, t.created_at, "Could not save the deal to the CRM", "bad")
            elif not any("deal" in s["text"] for s in steps[i]):
                add(i, t.created_at, "Saved the deal to HubSpot" if real_crm and not leads[i].demo
                    else "Saved the deal to the demo CRM")
        elif t.name == "calendar_book" and t.status == "ok" and d.get("start"):
            add(i, t.created_at, "Booked a call: " + meetings.label(datetime.fromisoformat(d["start"]), "Europe/Riga",
                                                                    "en"), "ok")
        elif t.kind == "job" and t.name == "followup":
            if t.status == "ok":
                add(i, t.created_at, f"Sent reminder {d.get('n')} of 2 by {CH.get(t.channel, t.channel)}")
            elif t.status == "error":
                add(i, t.created_at, f"Reminder {d.get('n')} was not delivered", "bad")
    for p in props:
        add(p.lead_id, p.created_at, "Drafted a proposal" + (", it waits for your approval" if p.status in
                                                                 ("pending", "failed") else ""), "warn" if p.status in
            ("pending", "failed") else "")
        if p.decided_at:   # решение по цене всегда за человеком: в панели или в Telegram
            touched.add(p.lead_id)
            done = {"sent": "Proposal sent after a manager approved it", "rejected": "A manager rejected the proposal"}
            if p.status in done:
                add(p.lead_id, p.decided_at, done[p.status], "ok" if p.status == "sent" else "")
    out = []
    for i, lead in leads.items():
        f = {k: v.value for k, v in facts[i].items()}
        if f.get("score") and int(float(f["score"])) and facts[i]["score"].updated_at > since:
            add(i, facts[i]["score"].updated_at, f"Scored {f['score']} of 100, {f.get('score_label') or 'cold'}")
        if f.get("handoff") and facts[i]["handoff"].updated_at > since:
            add(i, facts[i]["handoff"].updated_at, "Called a manager", "warn")
        if not steps[i]:
            continue
        steps[i].sort(key=lambda s: s["at"])
        out.append({"id": i, "who": f.get("company") or lead.name or f.get("name") or f"Visitor #{i}",
                    "demo": bool(lead.demo), "messages": wrote.get(i, 0), "alone": i not in touched, "steps": steps[i],
                    "last": steps[i][-1]["at"]})
    out.sort(key=lambda x: x["last"], reverse=True)
    speed.sort()
    return {"hours": hours, "leads": out[:limit], "jobs": jobs[::-1][:10], "summary": {
        "leads": len(out), "alone": sum(x["alone"] for x in out), "answers": len(speed),
        "median_s": round(speed[len(speed) // 2] / 1000) if speed else None,
        "booked": sum("Booked" in s["text"] for x in out for s in x["steps"]),
        "reminders": sum("Sent reminder" in s["text"] for x in out for s in x["steps"])}}
