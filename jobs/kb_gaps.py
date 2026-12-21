"""Вопросы, на которые база знаний не ответила. Агент ничего не придумывает: ответ пишет менеджер."""

import hashlib
import re
from datetime import datetime, timedelta

from sqlalchemy import select

from app import autopilot, guards, kb_docs
from app.db import session
from app.models import Lead, LeadFact, Message, Trace

DAYS, DONE = 7, "kb_gaps_done"


def _key(q: str) -> str:
    return hashlib.sha256(re.sub(r"\W+", " ", q.lower()).strip().encode()).hexdigest()[:12]


def find(now: datetime) -> list[dict]:
    """Поиски за неделю, где не нашлось ничего (агент ищет дважды: на языке лида и на любом)."""
    done = set(autopilot.get_list(DONE))
    with session() as db:
        rows = db.execute(select(Trace.request_id, Trace.data).where(
            Trace.kind == "kb", Trace.name == "search", Trace.request_id.is_not(None),
            Trace.created_at > now - timedelta(days=DAYS)).order_by(Trace.id)).all()
        best: dict[tuple[str, str], int] = {}
        for rid, d in rows:
            k = (rid, d.get("query") or "")
            best[k] = max(best.get(k, 0), d.get("hits") or 0)
        rids = {rid for (rid, _), hits in best.items() if hits == 0}
        if not rids:
            return []
        noise = select(LeadFact.lead_id).where(LeadFact.key == "lead_type")
        asked = {(m.meta or {}).get("request_id"): m for m in db.scalars(
            select(Message).join(Lead, Lead.id == Message.lead_id).where(
                Message.direction == "in", Message.created_at > now - timedelta(days=DAYS + 1),
                Message.meta["request_id"].as_string().in_(rids), Message.lead_id.not_in(noise)))}
    out: dict[str, dict] = {}
    for (rid, query), hits in best.items():
        m = asked.get(rid)
        if hits or not m or guards.looks_like_injection(m.text) or not query:
            continue
        key = _key(query)
        if key in done:
            continue
        g = out.setdefault(key, {"key": key, "topic": query, "asked": [], "times": 0})
        g["times"] += 1
        g["asked"] = (g["asked"] + [{"lead_id": m.lead_id, "text": m.text[:300], "at": m.created_at.isoformat()}])[-3:]
    return sorted(out.values(), key=lambda g: -g["times"])


def close(key: str, by: str | None = None) -> None:
    import json

    from app import control
    control.put(DONE, json.dumps((autopilot.get_list(DONE) + [key])[-500:]), by)


def answer(key: str, topic: str, text: str, by: str | None = None, embedder=None) -> dict:
    """Ответ менеджера становится документом базы знаний; цены в нём скрыты, пока их не подтвердят."""
    doc = kb_docs.add(f"answer-{key}", topic[:300], "txt", f"{topic}\n{text}", embedder)
    close(key, by)
    return doc
