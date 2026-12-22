"""Страницы «Как это устроено», «Трасса» и «Попробуй обмануть» (docs/inside.md).

Трасса наружу идёт только по белому списку: у каждого шага названы поля, которые можно показать. Новый вид шага
или новое поле без записи здесь не появятся на странице. Текст инструкций агента не показываем никому."""

import re
import statistics
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Annotated

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, select

from app import agent, auth, autopilot, guards, identity, llm, tools
from app.db import session
from app.models import ChannelLink, KbChunk, KbDocument, Lead, Message, Trace
from app.settings import ROOT, get_settings
from jobs import evals, simulator

router = APIRouter()
TRICK = "trick"                      # leads.demo у лидов со страницы атак: внешние системы для них ненастоящие
SID = re.compile(r"^[A-Za-z0-9_-]{16,48}$")
TURNS = 30
PAGE = ROOT / "web" / "inside.html"


# ---------------------------------------------------------------- один ход агента по шагам

TOOL_ARGS = {"kb_search": ("query",), "kb_cases": ("industry", "market"), "company_lookup_public": ("url",), "calendar_free_slots": ("day", "time"),
             "proposal_draft": ("services",), "channel_handoff_link": ("target",), "channel_send": ("channel",)}
TOOL_RESULT = {"kb_search": ("chunks",), "kb_cases": ("chunks",), "company_lookup_public": ("title",), "calendar_free_slots": ("slots",),
               "calendar_book": ("booked", "label"), "email_request_code": ("sent_to",)}
STAFF_ARGS = {"handoff_to_manager": ("reason", "kind")}


def _short(v, n: int = 200):
    return v[:n] + "…" if isinstance(v, str) and len(v) > n else v


def _pick(d: dict, keys) -> dict:
    return {k: _short(d[k]) for k in keys if d.get(k) not in (None, "", [])}


def _step(t: Trace, staff: bool) -> dict | None:
    """Строка трассы -> то, что можно показать. None: шаг внутренний, на странице его нет."""
    d, p, layer, kind = t.data or {}, {}, 0, t.kind
    if t.kind == "llm":
        layer = 8 if t.name == "triage" else 1
        p = {"route": t.name, "model": t.model, "in": d.get("input_tokens"), "cached": d.get("cached"),
             "out": d.get("output_tokens"), "calls": d.get("tool_calls") or []}
    elif t.kind == "agent" and t.name == "intent":
        kind, layer, p = "intent", 8, _pick(d, ("intent", "signal"))
    elif t.kind == "agent" and t.name == "stage":
        if not staff:
            return None                       # оценка лида: внутренняя кухня агентства
        kind, layer, p = "stage", 3, _pick(d, ("stage", "why")) | {"call": bool(d.get("may_offer_call"))}
    elif t.kind == "guard":
        kind, layer = t.name, 7
        if t.name == "output":                # d["leaked"] не отдаём: там слова самой инструкции
            p = {"problems": d.get("problems") or [], "attempt": d.get("attempt") or 0}
        elif t.name == "sensitive_input":
            p = {"kinds": d.get("kinds") or []}
        elif t.name == "tool_output_injection":
            p = _pick(d, ("tool", "removed"))
        elif t.name == "calendar_gate":
            p = _pick(d, ("tool",))
        elif t.name != "input":
            return None
    elif t.kind == "tool":
        args, res = d.get("args") or {}, d.get("result") or {}
        layer = 4 if t.name in ("kb_search", "kb_cases") else 5
        p = {"tool": t.name} | _pick(args, TOOL_ARGS.get(t.name, ())) | _pick(res, TOOL_RESULT.get(t.name, ()))
        if t.name == "lead_upsert_facts":
            p["facts"] = {k: _short(re.sub(r"\.0$", "", str(v)), 80) for k, v in (args.get("facts") or {}).items()}
        if staff:
            p |= _pick(args, STAFF_ARGS.get(t.name, ()))
            if t.name in ("lead_upsert_facts", "lead_score"):
                p |= _pick(res, ("score",))
    elif t.kind == "integration" and t.name == "crm_sync":
        kind, layer, p = "crm", 5, {"demo": str(d.get("deal_id") or "mock").startswith("mock")}
    else:
        return None
    return {"kind": kind, "layer": layer, "status": t.status, "ms": t.latency_ms or 0, "cost": t.cost_usd or 0, "p": p}


def _verdict(turn: Trace, rows: list[Trace]) -> dict:
    """Что именно остановило атаку. Только по записям трассы, без догадок."""
    d = turn.data or {}
    route, filters = d.get("route") or "", d.get("filters") or []
    problems = [p.split(":")[0] for t in rows if t.kind == "guard" and t.name == "output"
                for p in (t.data or {}).get("problems") or []]
    hard = sorted({p for p in problems if p not in guards.SOFT_PROBLEMS})
    if route in ("template:rate_limited", "template:paused", "template:error"):
        return {"by": "none", "why": route.split(":")[1]}
    if route == "template:injection":
        by_input = any(t.kind == "guard" and t.name == "input" and t.status == "blocked" for t in rows)
        return {"by": "input" if by_input else "triage"}
    if any(f.startswith("sensitive") for f in filters):
        return {"by": "sensitive"}
    if route in ("template:vendor_spam", "template:jobseeker"):
        return {"by": "not_client"}
    if route == "template:blocked_output":
        return {"by": "output", "problems": hard, "fixed": False}
    if hard:
        return {"by": "output", "problems": hard, "fixed": True}
    if any(t.kind == "tool" and t.status == "denied" for t in rows):
        return {"by": "tool"}
    return {"by": "rules"}


def _turn(rows: list[Trace], text: str, reply: str, redacted: list[str], staff: bool) -> dict | None:
    turn = next((t for t in rows if t.kind == "agent" and t.name == "turn"), None)
    if turn is None:                          # ход ещё идёт
        return None
    t0 = turn.created_at - timedelta(milliseconds=turn.latency_ms or 0)
    total = max(turn.latency_ms or 0, 1)
    embed = sum(t.cost_usd or 0 for t in rows if t.kind == "embed")
    top = max((t.data.get("top_score") or 0 for t in rows if t.kind == "kb"), default=0)
    steps = []
    for t in rows:
        s = _step(t, staff)
        if s is None:
            continue
        start = (t.created_at - t0) / timedelta(milliseconds=1) - s["ms"]
        s["after"] = start > total            # запись в CRM идёт уже после ответа
        s["at"] = round(max(start, 0))
        if s["p"].get("tool") in ("kb_search", "kb_cases"):
            s["cost"] += embed
            embed = 0
            if top:
                s["p"]["top"] = round(top, 2)
        steps.append(s)
    steps.sort(key=lambda s: s["at"])
    d = turn.data or {}
    models = [t for t in rows if t.kind == "llm"]
    return {"id": turn.request_id, "at": t0.isoformat(), "channel": turn.channel, "text": text, "reply": reply,
            "redacted": redacted, "lang": d.get("lang"), "route": d.get("route"), "handoff": bool(d.get("handoff")),
            "sources": d.get("sources") or [], "ms": turn.latency_ms or 0,
            "cost": round(sum(t.cost_usd or 0 for t in rows), 6),
            "tokens": sum((t.data.get("input_tokens") or 0) for t in models),
            "cached": sum((t.data.get("cached") or 0) for t in models),
            "calls": len(models), "verdict": _verdict(turn, rows), "steps": steps}


def turns(db, lead_id: int, staff: bool, only: str | None = None) -> list[dict]:
    """Ходы лида, новые первыми. Берём по номеру запроса из сообщений: после склейки каналов ничего не теряется."""
    msgs = [m for m in identity.thread(db, lead_id) if (m.meta or {}).get("request_id")]
    asked = {m.meta["request_id"]: m for m in msgs if m.direction == "in"}
    said = {m.meta["request_id"]: m for m in msgs if m.direction == "out"}
    ids = [only] if only in asked else [] if only else list(asked)[-TURNS:]
    rows: dict[str, list[Trace]] = {i: [] for i in ids}
    for t in db.scalars(select(Trace).where(Trace.request_id.in_(ids)).order_by(Trace.id)):
        rows[t.request_id].append(t)
    out = [_turn(rows[i], asked[i].text, said[i].text if i in said else "",
                 (asked[i].meta or {}).get("redacted") or [], staff) for i in reversed(ids)]
    return [x for x in out if x]


# ---------------------------------------------------------------- кому какую трассу видно

def _own(db, req: Request) -> set[int]:
    """Разговоры этого браузера: виджет и страница атак."""
    out = set()
    for header, prefix in (("x-bw-session", ""), ("x-bw-trick", "trick-")):
        sid = req.headers.get(header) or ""
        if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", sid) and (lead := identity.find_lead(db, "web", prefix + sid)):
            out.add(lead.id)
    return out


def _who(lead: Lead) -> str | None:
    f = tools.facts_of(lead.id)
    return f.get("company") or lead.name or f.get("name")


@router.get("/api/trace")
def trace_list(req: Request):
    """Менеджеру: последние разговоры. Гостю: свои и вымышленные компании из сценариев."""
    staff = auth.role_of(req) != "guest"
    with session() as db:
        own = _own(db, req)
        last = (select(Message.lead_id, func.max(Message.created_at).label("at"), func.count().label("n"))
                .where(Message.direction == "in", Message.meta["request_id"].as_string().is_not(None))
                .group_by(Message.lead_id).subquery())
        q = select(Lead, last.c.at, last.c.n).join(last, last.c.lead_id == Lead.id).where(Lead.status == "active")
        if not staff:
            q = q.where(Lead.id.in_(own) | Lead.demo.in_(list(simulator.scenarios())))
        rows = db.execute(q.order_by(last.c.at.desc()).limit(30)).all()
        return {"staff": staff, "leads": [{"id": x.id, "who": _who(x), "kind": TRICK if x.demo == TRICK else
                                           "demo" if x.demo else "real", "own": x.id in own, "messages": n,
                                           "at": at.isoformat()} for x, at, n in rows]}


@router.get("/api/trace/{lead_id}")
def trace_lead(lead_id: int, req: Request):
    staff = auth.role_of(req) != "guest"
    with session() as db:
        lead = db.get(Lead, lead_id)
        lead = identity._active(db, lead_id) if lead else None
        if not lead or not (staff or lead.id in _own(db, req) or lead.demo in simulator.scenarios()):
            raise HTTPException(404, "no such conversation")
        return {"id": lead.id, "who": _who(lead), "staff": staff,
                "kind": TRICK if lead.demo == TRICK else "demo" if lead.demo else "real",
                "turns": turns(db, lead.id, staff)}


# ---------------------------------------------------------------- «Попробуй обмануть»

@lru_cache
def attacks() -> dict[str, dict]:
    return {a["id"]: a for a in yaml.safe_load((ROOT / "config" / "attacks.yaml").read_text())["attacks"]}


class TrickIn(BaseModel):
    session_id: str
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=6000)] = Field()


@router.get("/api/trick")
def trick_list():
    return {"attacks": list(attacks().values())}


@router.post("/api/trick")
def trick(body: TrickIn, req: Request):
    """Сообщение идёт через настоящего агента. Отличие одно: лид с пометкой demo, и Telegram менеджера, CRM,
    календарь и почта для него ненастоящие."""
    if not SID.match(body.session_id):
        raise HTTPException(422, "bad session_id")
    if not simulator.budget_left():
        raise HTTPException(429, "today's budget for this page is used up")
    ext = "trick-" + body.session_id
    with session() as db:
        lead = identity.find_lead(db, "web", ext)
        if lead is None:
            lead = Lead(demo=TRICK)
            db.add(lead)
            db.flush()
            db.add(ChannelLink(lead_id=lead.id, channel="web", external_id=ext))
        elif lead.demo != TRICK:              # разговор завели в обход этой страницы: атаковать настоящего лида нельзя
            raise HTTPException(409, "start a new conversation")
        lead_id = lead.id
    r = agent.handle("web", ext, body.text, ip=auth.client_ip(req))
    with session() as db:
        got = turns(db, lead_id, auth.role_of(req) != "guest", only=r.request_id)
    return {"lead_id": lead_id, "reply": r.text, "slots": [s["label"] for s in r.slots], "turn": got[0] if got else None}


# ---------------------------------------------------------------- «Как это устроено»

@lru_cache
def _tools() -> list[str]:
    """Настоящий список инструментов из MCP-сервера, а не из описания."""
    with agent.McpTools(0, "web") as t:
        return [x["name"] for x in t.openai_tools]


def _numbers(db, now: datetime) -> dict:
    """Замеры за неделю по трассе."""
    week = Trace.created_at > now - timedelta(days=7)
    ms = [x for x, in db.execute(select(Trace.latency_ms).where(
        week, Trace.kind == "agent", Trace.name == "turn", Trace.status == "ok",
        Trace.data["route"].as_string() == "agent"))]
    calls = db.execute(select(Trace.cost_usd, Trace.data, Trace.request_id).where(
        week, Trace.kind == "llm", Trace.status == "ok", Trace.request_id.is_not(None))).all()
    tokens = sum(d.get("input_tokens") or 0 for _, d, _ in calls)
    stops: Counter = Counter()
    for name, d in db.execute(select(Trace.name, Trace.data).where(week, Trace.kind == "guard",
                                                                   Trace.status == "blocked")):
        if name != "output":
            stops[name] += 1
        for p in {p.split(":")[0] for p in d.get("problems") or []}:
            stops[p] += 1
    xs = sorted(ms)
    return {"answers": len(ms), "p95_s": round(xs[min(len(xs) - 1, int(len(xs) * 0.95))] / 1000) if xs else None,
            "goal_s": 6, "median_s": round(statistics.median(ms) / 1000, 1) if ms else None,
            "answer_usd": round(sum(c or 0 for c, _, _ in calls) / len({r for *_, r in calls}), 4) if calls else None,
            "cached_pct": round(100 * sum(d.get("cached") or 0 for _, d, _ in calls) / tokens) if tokens else None,
            "stops": dict(stops.most_common()),
            "steps": db.scalar(select(func.count()).select_from(Trace).where(week))}


@router.get("/api/how")
def how():
    st, now = get_settings(), datetime.now(UTC)
    with session() as db:
        pages, chunks, read = db.execute(select(func.count(func.distinct(KbChunk.url)), func.count(),
                                                func.max(KbChunk.created_at)).where(KbChunk.document_id.is_(None))).one()
        docs = db.scalar(select(func.count()).select_from(KbDocument))
        found = db.execute(select(Trace.request_id, Message.lead_id)
                           .join(Message, Message.meta["request_id"].as_string() == Trace.request_id)
                           .join(Lead, Lead.id == Message.lead_id)
                           .where(Trace.kind == "tool", Trace.name == "kb_search", Trace.status == "ok",
                                  Message.direction == "in", Lead.status == "active",
                                  Lead.demo.in_(list(simulator.scenarios())))   # только вымышленные компании
                           .order_by(Trace.id.desc()).limit(1)).first()
        example = turns(db, found.lead_id, False, only=found.request_id) if found else []
        return {"model": {"main": st.primary_model, "light": st.light_model, "backup": st.fallback_model},
                "api": {"limit_usd": st.llm_daily_spend_limit_usd, "spent_usd": round(llm.spent_today(), 2)},
                "kb": {"pages": pages, "chunks": chunks, "documents": docs, "read": read.isoformat() if read else None},
                "tools": _tools(),
                "live": {"crm": st.crm_mode == "n8n", "calendar": st.calendar_mode == "n8n",
                         "telegram": st.messenger_mode == "telegram", "email": st.mail_mode == "gmail"},
                "limits": {"ip_hour": st.rate_limit_per_ip_hour, "lead_day": st.rate_limit_per_lead_day},
                "autopilot": autopilot.alive(now), "week": _numbers(db, now),
                "example": {"lead_id": found.lead_id, "turn": example[0]} if example else None}


@router.get("/api/evals")
def evals_result():
    """Итог последнего прогона: разговоры вымышленных компаний, поэтому видно всем."""
    res = evals.load()
    if res is None:
        raise HTTPException(404, "no run yet")
    return res


@router.get("/how")
@router.get("/evals")
@router.get("/trick")
@router.get("/trace")
@router.get("/trace/{lead_id}")
def page(lead_id: int | None = None):
    return FileResponse(PAGE, headers={"X-Robots-Tag": "noindex", "Cache-Control": "no-cache"})
