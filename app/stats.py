"""Статистика вверху вкладки Autopilot: расход, цена лида, звонки, скорость и что требует внимания.

Отдельных таблиц нет: всё считается из расхода по дням, трассы, лидов и предложений (docs/autopilot.md).
Сутки здесь те же, что у дневного лимита: по UTC. Лиды периода = те, кто впервые написал в эти дни; все доли,
цена и звонки считаются по ним. Демо-лиды и страница атак не в счёт, но их расход виден в расходе за день."""

import math
import statistics
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import func, select

from app import crm, llm
from app.db import session
from app.models import EmailMessage, Lead, LeadFact, Message, Proposal, Trace, UsageLedger
from app.settings import get_settings

PERIODS = (7, 30)
ENOUGH = 20           # меньше лидов: цена, скорость и прогноз случайны, не показываем
GOAL_S = 6            # цель по времени ответа
SLOW_MS = 20_000
NOT_ANSWERED = {"template:paused", "template:error"}   # клиент получил заглушку, агент сам к вопросу не вернётся
FACTS = ("lead_type", "score", "handoff", "meeting_at", "stage", "crm_status", "company", "name")
CH = {"web": "the web chat", "telegram": "Telegram", "email": "email"}


def _midnight(d: date) -> datetime:
    return datetime.combine(d, time(), UTC)


def _p95(xs: list[int]) -> int:
    return sorted(xs)[math.ceil(0.95 * len(xs)) - 1]


def stats(now: datetime, days: int = 7) -> dict:
    today = now.astimezone(UTC).date()
    first = today - timedelta(days=days - 1)
    since = _midnight(first)
    limit = get_settings().llm_daily_spend_limit_usd
    with session() as db:
        rows = {x.id: x for x in db.execute(select(Lead.id, Lead.created_at, Lead.status, Lead.merged_into, Lead.demo, Lead.name))}

        def root(i: int | None) -> int | None:
            """Склеенный лид -> живой: его расход и ошибки относятся к живому. Демо и удалённые -> None."""
            seen = set()
            while i in rows and rows[i].merged_into is not None and i not in seen:
                seen.add(i)
                i = rows[i].merged_into
            return i if i in rows and rows[i].status == "active" and not rows[i].demo else None

        new = {i for i, x in rows.items() if root(i) == i and x.created_at >= since}
        real = [i for i in rows if root(i) == i]
        facts: dict[int, dict] = {i: {} for i in real}
        at: dict[int, datetime] = {}
        for f in db.scalars(select(LeadFact).where(LeadFact.lead_id.in_(real), LeadFact.key.in_(FACTS))):
            facts[f.lead_id][f.key] = f.value
            if f.key == "crm_status":
                at[f.lead_id] = f.updated_at
        spent = dict(db.execute(select(UsageLedger.day, func.sum(UsageLedger.cost_usd))
                                .where(UsageLedger.day >= first).group_by(UsageLedger.day)).all())
        cost = sum(c or 0 for i, c in db.execute(select(Trace.lead_id, func.sum(Trace.cost_usd)).where(
            Trace.created_at >= since, Trace.lead_id.is_not(None)).group_by(Trace.lead_id)) if root(i) in new)
        turns = [(root(i), ch, ms or 0, t) for i, ch, ms, t in db.execute(select(
            Trace.lead_id, Trace.channel, Trace.latency_ms, Trace.created_at).where(
            Trace.created_at >= since, Trace.kind == "agent", Trace.name == "turn", Trace.status == "ok",
            Trace.data["route"].as_string() == "agent").order_by(Trace.id)) if root(i)]
        corrected = {rid or n for i, rid, n in db.execute(select(Trace.lead_id, Trace.request_id, Trace.id).where(
            Trace.created_at >= since, Trace.kind == "guard", Trace.name == "output", Trace.status == "blocked"))
            if root(i) in new}
        proposals = {i for i, in db.execute(select(Proposal.lead_id).where(Proposal.status == "sent"))} & new
        no_call = [(root(i), t) for i, t in db.execute(select(Trace.lead_id, Trace.created_at).where(
            Trace.created_at >= since, Trace.kind == "integration", Trace.name == "calendar_book",
            Trace.status == "error").order_by(Trace.id))]
        mails = {root(i): (st, t) for i, st, t in db.execute(select(
            EmailMessage.lead_id, EmailMessage.status, EmailMessage.created_at).where(
            EmailMessage.direction == "out", EmailMessage.created_at >= since).order_by(EmailMessage.created_at))}
        last = {i: (meta or {}, t) for i, meta, t in db.execute(select(Message.lead_id, Message.meta, Message.created_at).where(
            Message.lead_id.in_(real), Message.direction == "out", Message.created_at >= since)
            .order_by(Message.created_at, Message.id))}

    def item(tone: str, title: str, text: str, when: datetime | None = None, lead: int | None = None) -> dict:
        f = facts.get(lead, {})
        return {"tone": tone, "title": title, "text": text, "at": when.isoformat() if when else None, "lead_id": lead,
                "who": (f.get("company") or rows[lead].name or f.get("name") or f"Visitor #{lead}") if lead else None}

    # что требует внимания: только то, что ещё не исправилось само
    todo = [item("bad", "No answer from the agent", "The lead got “leave your contact” or “a manager will reply”. "
                 "Answer yourself: the agent will not come back to this question.", t, i)
            for i, (m, t) in last.items() if m.get("route") in NOT_ANSWERED]
    todo += [item("bad", "Call was not booked", "The calendar did not answer. Agree on a time with the lead.", t, i)
             for i, t in dict(no_call).items() if i and not facts[i].get("meeting_at")]
    todo += [item("bad", "Deal is not saved in the CRM", "It is tried again after the lead’s next message, or save it now from the lead’s card.", at[i], i)
             for i in real if facts[i].get("crm_status") == "failed"]
    todo += [item("bad", "Email was not delivered", "The lead did not get the last email.", t, i)
             for i, (st, t) in mails.items() if i and st == "failed"]
    todo.sort(key=lambda x: x["at"], reverse=True)
    for ch, where in CH.items():
        slow = [(i, t) for i, c, ms, t in turns if c == ch and ms > SLOW_MS]
        if slow:
            n = len(slow)
            todo.append(item("warn", f"Slow answers in {where}", f"{n} {'answer' if n == 1 else 'answers'} took more than "
                             f"{SLOW_MS // 1000} seconds. The latest one:", slow[-1][1], slow[-1][0]))
    used = llm.spent_today()
    if used >= limit:
        todo.insert(0, item("bad", "Daily AI limit reached", "New messages get “leave your email or phone” instead of an answer"
                            + (", and the manager gets a Telegram message about each one." if get_settings().messenger_mode == "telegram" else ".")))

    n, booked = len(new), sum(bool(facts[i].get("meeting_at")) for i in new)
    enough = n >= ENOUGH
    per_day = {}
    for i in new:
        d = rows[i].created_at.astimezone(UTC).date()
        per_day[d] = per_day.get(d, 0) + 1
    ms = [x for _, _, x, _ in turns]
    each = cost / n if enough and cost else None
    return {
        "days": days, "enough": ENOUGH, "limit_usd": limit, "spent_usd": round(used, 4),
        "resets_at": _midnight(today + timedelta(days=1)).isoformat(),
        "leads": n, "qualified": sum(crm.eligible(facts[i])[0] for i in new), "booked": booked, "proposals": len(proposals),
        "manager": sum(bool(facts[i].get("handoff")) for i in new), "corrected": len(corrected),
        "per_lead_usd": round(each, 4) if each else None, "per_call_usd": round(cost / booked, 4) if each and booked else None,
        "leads_a_day": math.floor(limit / each) if each else None,
        "median_s": round(statistics.median(ms) / 1000) if enough and ms else None,
        "p95_s": round(_p95(ms) / 1000) if enough and ms else None, "goal_s": GOAL_S,
        "by_day": [{"day": d.isoformat(), "usd": round(spent.get(d) or 0, 4), "leads": per_day.get(d, 0)}
                   for d in (first + timedelta(days=k) for k in range(days))],
        "attention": todo[:12], "attention_total": len(todo)}
