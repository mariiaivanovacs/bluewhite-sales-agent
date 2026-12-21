"""Демо-лиды: ночью пишут по сценариям, агент отвечает им по-настоящему (модель настоящая).

Настоящих лидов не касается: симулятор заводит своих с пометкой leads.demo, пишет только от их имени,
а календарь, CRM, почта и Telegram для них всегда ненастоящие (app/integrations.get)."""

import logging
import uuid
from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import yaml
from sqlalchemy import delete, func, select

from app import agent, autopilot, control, guards, identity, llm, meetings, tools
from app.db import session
from app.models import (
    ChannelLink,
    EmailMessage,
    HandoffToken,
    Lead,
    LeadFact,
    Message,
    Proposal,
    Trace,
    VerificationCode,
)
from app.settings import ROOT, get_settings
from app.trace import span

log = logging.getLogger("simulator")
PAUSE = timedelta(seconds=20)       # между ответом агента и следующей репликой
LATE = timedelta(minutes=45)        # проспали слот сильнее: пропускаем
GIVE_UP = timedelta(hours=2)        # разговор, который не доиграли, бросаем
BUDGET_SHARE = 0.5                  # половина дневного лимита всегда остаётся живым людям


class DemoDenied(ValueError):
    pass


@lru_cache
def config() -> dict:
    return yaml.safe_load((ROOT / "config" / "demo_leads.yaml").read_text())


def scenarios() -> dict[str, dict]:
    return {s["id"]: s for s in config()["scenarios"]}


def _budget_left() -> bool:
    return llm.spent_today() < get_settings().llm_daily_spend_limit_usd * BUDGET_SHARE


def start(now: datetime) -> int:
    """Завести следующего демо-лида по кругу. Первую реплику напишет ближайший тик."""
    if control.paused():
        raise DemoDenied("The agent is stopped for everyone. Turn it on first.")
    if not _budget_left():
        raise DemoDenied("Half of today's AI budget is used. The rest is kept for real visitors.")
    if running(now):
        raise DemoDenied("A demo lead is already talking to the agent. Wait until it finishes.")
    ids = list(scenarios())
    last = control.get("sim_last")
    sc = scenarios()[ids[(ids.index(last) + 1) % len(ids)] if last in ids else ids[0]]
    tag = uuid.uuid4().hex[:6]
    ext = sc["email"].replace("@", f".{tag}@") if sc["channel"] == "email" else f"demo-lead-{tag}-{uuid.uuid4().hex[:8]}"
    with session() as db:
        lead = Lead(demo=sc["id"], created_at=now)
        db.add(lead)
        db.flush()
        db.add(ChannelLink(lead_id=lead.id, channel=sc["channel"], external_id=ext))
        lid = lead.id
    control.put("sim_last", sc["id"], "jobs")
    return lid


def running(now: datetime) -> list[int]:
    with session() as db:
        ids = db.scalars(select(Lead.id).where(Lead.demo.is_not(None), Lead.status == "active", Lead.paused_at.is_(None),
                                               Lead.created_at > now - GIVE_UP).order_by(Lead.id)).all()
    return [i for i in ids if _next(i) is not None]


def _next(lead_id: int) -> str | dict | None:
    """Следующая реплика = столько, сколько лид уже написал. None: разговор окончен."""
    with session() as db:
        lead = db.get(Lead, lead_id)
        n = db.scalar(select(func.count()).select_from(Message).where(Message.lead_id == lead_id,
                                                                     Message.direction == "in"))
    steps = scenarios().get(lead.demo, {}).get("steps", [])
    if n >= len(steps):
        return None
    if isinstance(steps[n], dict) and tools.facts_of(lead_id).get("meeting_at"):
        return None
    return steps[n]


def _words(lead_id: int, step: str | dict, now: datetime) -> str:
    if isinstance(step, str):
        return step
    with session() as db:
        lang = guards.lang_of([m.text for m in identity.thread(db, lead_id, last=6) if m.direction == "in"])
    slots = meetings.offered_labels(tools.facts_of(lead_id), lang, now)
    if slots:
        return step["pick_slot"].format(slot=slots[0]["label"])
    return "Which times are free for a call this week?" if lang == "en" else "Какое время свободно для созвона?"


def step(lead_id: int, now: datetime, model: llm.LLM | None = None) -> bool:
    """Одна реплика лида и ответ агента."""
    with session() as db:
        lead = db.get(Lead, lead_id)
        if not lead or not lead.demo:
            raise ValueError("not a demo lead")   # чужим лидам симулятор не пишет никогда
        last = identity.thread(db, lead_id, last=1)
        links = identity.channels_of(db, lead_id)
        mail_id = db.scalar(select(EmailMessage.message_id).where(EmailMessage.lead_id == lead_id,
                                                                  EmailMessage.direction == "out")
                            .order_by(EmailMessage.created_at.desc()).limit(1))
        sc = scenarios()[lead.demo]
    if last and now - last[0].created_at < PAUSE:
        return False
    nxt = _next(lead_id)
    if nxt is None:
        return False
    text = _words(lead_id, nxt, now)
    ext = links[sc["channel"]][0]
    if sc["channel"] == "email":
        from channels import email as mail
        mail.process(mail.fake_letter(ext, sc.get("subject"), text, mail_id), llm=model, simulated=True)
    else:
        agent.handle(sc["channel"], ext, text, llm=model)
    return True


def _slot(now: datetime) -> datetime | None:
    """Последний наступивший час из расписания."""
    riga = ZoneInfo(get_settings().meeting_tz)
    day = now.astimezone(riga).date()
    times = [datetime.combine(d, time.fromisoformat(t), riga) for d in (day - timedelta(days=1), day)
             for t in config()["night_slots"]]
    return max((t for t in times if t <= now), default=None)


def next_slot(now: datetime) -> datetime:
    riga = ZoneInfo(get_settings().meeting_tz)
    day = now.astimezone(riga).date()
    return min(t for d in (day, day + timedelta(days=1)) for x in config()["night_slots"]
               if (t := datetime.combine(d, time.fromisoformat(x), riga)) > now)


def run(now: datetime, model: llm.LLM | None = None) -> None:
    """Каждые несколько секунд: продолжить начатый разговор; по расписанию начать новый."""
    if control.paused():
        return
    for lid in running(now):
        if _budget_left():
            step(lid, now, model)
        return                          # по одному разговору за раз
    if not autopilot.on("demo"):
        return
    slot, fired = _slot(now), autopilot.mark("sim_slot")
    if slot and (fired is None or slot > fired):
        control.put("sim_slot", slot.astimezone(UTC).isoformat(), "jobs")
        if now - slot < LATE:
            try:
                start(now)
            except DemoDenied as e:
                log.info("demo lead skipped: %s", e)


def clean(now: datetime) -> int:
    """Удалить старых демо-лидов. Только с пометкой demo; переписку настоящих людей не трогаем."""
    with session() as db:
        old = list(db.scalars(select(Lead.id).where(
            Lead.demo.is_not(None), Lead.created_at < now - timedelta(days=config()["keep_days"]),
            Lead.id.not_in(select(Lead.merged_into).where(Lead.merged_into.is_not(None))))))
        if not old:
            return 0
        for t in (Proposal, EmailMessage, HandoffToken, VerificationCode, LeadFact, Message, ChannelLink, Trace):
            db.execute(delete(t).where(t.lead_id.in_(old)))
        db.execute(delete(Lead).where(Lead.id.in_(old)))
    with span("job", "demo_clean", removed=len(old)):
        return len(old)
