"""Утренняя сводка менеджеру в Telegram: 09:00 по Риге, один раз в день. Нечего сказать = не пишем."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app import control, integrations, llm, meetings
from app.db import session
from app.models import Lead, LeadFact, Message, Proposal, Trace
from app.settings import get_settings
from app.trace import span
from jobs import kb_gaps

HOUR, LATEST = 9, 12    # если сервер в 9 лежал, пришлём до полудня; позже уже не «утренняя»


def build(now: datetime) -> str | None:
    since = now - timedelta(days=1)
    with session() as db:
        wrote = set(db.scalars(select(Message.lead_id).where(Message.direction == "in", Message.created_at > since)))
        leads = {x.id: x for x in db.scalars(select(Lead).where(Lead.status == "active"))}
        facts: dict[int, dict] = {}
        for f in db.scalars(select(LeadFact).where(LeadFact.lead_id.in_(leads))):
            facts.setdefault(f.lead_id, {})[f.key] = f.value
        waiting = set(db.scalars(select(Proposal.lead_id).where(Proposal.status.in_(("pending", "failed")))))
        reminders = db.scalar(select(func.count()).select_from(Trace).join(Lead, Lead.id == Trace.lead_id).where(
            Trace.kind == "job", Trace.name == "followup", Trace.status == "ok", Trace.created_at > since,
            Lead.demo.is_(None)))

    def who(i: int) -> str:
        f = facts.get(i, {})
        return f.get("company") or leads[i].name or f.get("name") or f"лид #{i}"

    def f(i: int, k: str) -> str:
        return facts.get(i, {}).get(k) or ""

    link = get_settings().public_base_url.rstrip("/") + "/console"
    real = [i for i, x in leads.items() if not x.demo]
    active = [i for i in real if i in wrote]
    new = [i for i in active if leads[i].created_at > since]
    hot = [i for i in active if f(i, "score_label") == "hot"]
    human = [i for i in real if leads[i].paused_at is None and f(i, "handoff") and not f(i, "meeting_at")
             and i in wrote]
    asked = [i for i in real if leads[i].paused_at is None and f(i, "question") and i not in human and i in wrote]
    calls = []
    for i in real:
        if at := f(i, "meeting_at"):
            t = datetime.fromisoformat(at)
            if now < t < now + timedelta(days=1):
                calls.append((t, i))
    lines = []
    if active:
        lines.append(f"💬 Писали: {len(active)}, из них новых: {len(new)}")
    if hot:
        lines.append("🔥 Горячие: " + ", ".join(who(i) for i in hot[:5]))
    if human:
        lines.append("🙋 Ждут человека: " + ", ".join(who(i) for i in human[:5]))
    if asked:
        lines.append("❓ Нужен ваш ответ на вопрос: " + ", ".join(who(i) for i in asked[:5]))
    if prop := [i for i in real if i in waiting]:
        lines.append("🟡 Предложения ждут решения: " + ", ".join(who(i) for i in prop[:5]))
    for t, i in sorted(calls):
        lines.append(f"📅 Созвон: {who(i)}, {meetings.label(t, get_settings().meeting_tz, 'ru')}")
    if reminders:
        lines.append(f"🔁 Напоминаний отправлено: {reminders}")
    if gaps := len(kb_gaps.find(now)):
        lines.append(f"❓ Вопросы без ответа в базе знаний: {gaps}")
    demo = [i for i in wrote if i in leads and leads[i].demo]
    if demo:
        lines.append(f"🧪 Демо-лидов обработано: {len(demo)}")
    if not lines:
        return None
    return "\n".join(["☀️ Доброе утро! За последние сутки:", "", *lines, "",
                      f"Расход на ИИ сегодня: ${llm.spent_today():.2f}", link])


def run(now: datetime) -> bool:
    local = now.astimezone(ZoneInfo(get_settings().meeting_tz))
    today = local.date().isoformat()
    if not HOUR <= local.hour < LATEST or control.get("digest_last") == today:
        return False
    control.put("digest_last", today, "jobs")   # сначала отметка: лучше пропустить, чем прислать дважды
    text = build(now)
    if not text:
        return False
    with span("job", "digest", text=text):
        integrations.get("messenger").send("manager", text)
    return True


def next_at(now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    local = now.astimezone(ZoneInfo(get_settings().meeting_tz))
    at = local.replace(hour=HOUR, minute=0, second=0, microsecond=0)
    done = control.get("digest_last") == local.date().isoformat()
    return at + timedelta(days=1) if done or local.hour >= LATEST else at
