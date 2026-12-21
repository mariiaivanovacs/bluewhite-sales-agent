"""Синхронизация лида с HubSpot (через n8n). Решает код, не модель: кого, что и когда отправлять.
Случаи: docs/hubspot.md."""

import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, datetime

from sqlalchemy import text

from app import deals, identity, integrations, scoring
from app.db import session
from app.integrations.n8n_crm import StaleId
from app.models import LeadFact
from app.settings import get_settings
from app.trace import span

log = logging.getLogger("crm")

NOISE = {"vendor_spam", "jobseeker"}
# «Встреча назначена» только когда она правда забронирована (Cal.com). Предложили звонок или передали менеджеру:
# это ещё qualifiedtobuy, а срочность видна по приоритету и заметке.
DEAL_STAGE = {"booked": "appointmentscheduled"}  # остальное qualifiedtobuy
RETRY_DELAYS = (1, 3, 9)
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="crm")


def priority(score: int) -> str:
    return "high" if score >= 70 else "medium" if score >= 40 else "low"


def deal_url(deal_id: str | None) -> str | None:
    portal = get_settings().hubspot_portal_id
    if not deal_id or not portal or str(deal_id).startswith("mock-"):
        return None
    return f"https://app.hubspot.com/contacts/{portal}/record/0-3/{deal_id}"


def _int(v, d=0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return d


def eligible(facts: dict) -> tuple[bool, str]:
    if facts.get("lead_type") in NOISE:
        return False, f"not a client: {facts['lead_type']}"
    score = _int(facts.get("score"))
    if score >= get_settings().crm_min_score or facts.get("handoff") or facts.get("meeting_at") \
            or facts.get("stage") in ("book", "booked", "manager"):
        return True, "qualified"
    return False, f"score {score} < {get_settings().crm_min_score}"


def build(lead_id: int, known: tuple[str | None, dict, dict] | None = None) -> tuple[dict | None, str, dict]:
    """Вернуть (данные для CRM или None, причина, факты). В CRM уходит только нужное, без переписки.
    known = (имя, факты, каналы): панель читает их сразу для всех лидов, чтобы не ходить в базу за каждым."""
    if known:
        lid, (name, facts, channels) = lead_id, known
    else:
        with session() as db:
            lead = identity._active(db, lead_id)
            facts = {f.key: f.value for f in db.query(LeadFact).filter(LeadFact.lead_id == lead.id)}
            channels = identity.channels_of(db, lead.id)
            lid, name = lead.id, lead.name
    ok, why = eligible(facts)
    if not ok:
        return None, why, facts
    score = _int(facts.get("score"))
    _, reasons = scoring.score(facts)
    emails = channels.get("email") or []
    contact = {k: v for k, v in {
        "email": emails[0] if emails else None,   # только подтверждённый кодом или ответом на наше письмо
        "firstname": name or facts.get("name") or f"BW visitor #{lid}",  # чтобы контакт не был «Unknown»
        "company": facts.get("company"), "website": facts.get("website"), "jobtitle": facts.get("role"),
    }.items() if v}
    title = facts.get("company") or name or f"Visitor #{lid}"
    stage = ("booked" if facts.get("meeting_at") else "manager" if facts.get("handoff")
             else (facts.get("stage") or "contact"))
    result = deals.call_result(facts)
    desc = "\n".join(x for x in (
        f"Score: {score}/100 ({', '.join(reasons)})" if reasons else f"Score: {score}/100",
        f"Niche: {facts['niche']}" if facts.get("niche") else "",
        f"Market: {facts['market']}" if facts.get("market") else "",
        f"Budget, EUR/month: {_int(facts['budget_eur_month'])}" if facts.get("budget_eur_month") else "",
        f"Start in, months: {_int(facts['timeline_months'])}" if facts.get("timeline_months") else "",
        f"Sales stage (agent): {stage}",
        f"Meeting: {facts['meeting_at']}" if facts.get("meeting_at") else "",
        f"Call result: {result['label']}" if result else "",
        f"Channels: {', '.join(sorted(channels))}",
        "Source: BlueWhite Sales Agent demo",
    ) if x)
    deal = {"dealname": f"BW #{lid} · {title}"[:200], "pipeline": "default",
            "dealstage": result["dealstage"] if result else DEAL_STAGE.get(stage, "qualifiedtobuy"), "hs_priority": priority(score),
            "description": desc[:5000]}
    budget = _int(facts.get("budget_eur_month"), 0)
    if budget:
        deal["amount"] = str(budget)
    payload = {"lead_id": lid, "contact_id": facts.get("crm_contact_id"), "deal_id": facts.get("crm_deal_id"),
               "contact": contact, "deal": deal, "note": None}
    note_key = f"{stage}|{facts.get('handoff') or ''}|{facts.get('meeting_at') or ''}"
    if result:
        note_key += f"|{result['key']}|{result['at']}"
    if note_key != facts.get("crm_note_key"):
        parts = [f"Agent stage: {stage}. Score {score}/100."]
        if result:
            parts.append(f"Call on {facts['meeting_at']}: {result['label']}. {result['note']}".strip())
        elif facts.get("meeting_at"):
            parts.append(f"Meeting booked via Cal.com: {facts['meeting_at']}.")
        elif facts.get("meeting_cancelled"):
            parts.append(f"Meeting was cancelled in Cal.com: {facts['meeting_cancelled']}.")
        if facts.get("handoff"):
            parts.append("Handed to manager: " + str(facts["handoff"]).split(":", 1)[-1].strip())
        payload["note"] = " ".join(parts)[:4000]
    payload["_note_key"] = note_key
    return payload, "qualified", facts


def _fingerprint(p: dict) -> str:
    core = {k: p[k] for k in ("contact", "deal")}  # заметка не входит: у неё свой ключ (этап + передача)
    return hashlib.sha256(json.dumps(core, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def sync_lead(lead_id: int, force: bool = False) -> dict:
    """Отправить лида в CRM. Возвращает статус для панели. Ошибки не бросает: агент работает дальше."""
    with session() as db:
        lid = identity._active(db, lead_id).id
        # одна синхронизация лида за раз во всех процессах (api, бот): иначе два первых вызова создадут две сделки
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 7_300_000_000 + lid})
        payload, why, facts = build(lid)
        if payload is None:
            return {"status": "skipped", "why": why}
        note_key = payload.pop("_note_key")
        fp = _fingerprint(payload)
        if (not force and not payload.get("note") and fp == facts.get("crm_fingerprint")
                and facts.get("crm_status") == "ok"):
            return {"status": "unchanged"}
        with span("integration", "crm_sync", lead_id=lid, deal_id=payload.get("deal_id"),
                  note=bool(payload.get("note")), force=force) as s:
            last = None
            for i, delay in enumerate((0, *RETRY_DELAYS)):
                if delay:
                    time.sleep(delay)
                try:
                    out = integrations.get("crm", lid).sync(payload)
                    break
                except StaleId as e:  # запись удалили в HubSpot: забыть id и сразу создать заново
                    log.warning("crm: %s for lead %s, recreating", e, lid)
                    s.data.setdefault("recreated", []).append(e.what)
                    if e.what == "contact":
                        payload["contact_id"] = payload["deal_id"] = None  # новая сделка к новому контакту
                    else:
                        payload["deal_id"] = None
                    payload["note"] = payload["note"] or f"Re-created after deletion in HubSpot. {facts.get('stage') or ''}".strip()
                    try:
                        out = integrations.get("crm", lid).sync(payload)
                        break
                    except Exception as e2:  # noqa: BLE001
                        last = str(e2)[:200]
                except Exception as e:  # noqa: BLE001 — сеть, n8n, HubSpot: повторяем, потом показываем
                    last = str(e)[:200] if isinstance(e, RuntimeError) else f"{type(e).__name__}: {str(e)[:200]}"
                    log.warning("crm sync for lead %s failed (try %s): %s", lid, i + 1, last)
            else:
                s.status = "error"
                s.data["error"] = last
                was_failed = facts.get("crm_status") == "failed"
                for k, v in (("crm_status", "failed"), ("crm_error", last)):
                    identity.set_fact(db, lid, k, v, source="crm")
                if not was_failed:  # одно уведомление на серию сбоев, а не на каждое сообщение
                    integrations.notify_manager(
                        f"HubSpot: не удалось записать лида #{lid} ({last}). Повторить можно в панели.", lid)
                return {"status": "failed", "error": last}
            s.data.update(contact_id=out.get("contact_id"), deal_id=out.get("deal_id"), note_id=out.get("note_id"))
        now = datetime.now(UTC).isoformat(timespec="seconds")
        for k, v in (("crm_contact_id", out.get("contact_id")), ("crm_deal_id", out.get("deal_id")),
                     ("crm_status", "ok"), ("crm_error", ""), ("crm_synced_at", now), ("crm_fingerprint", fp),
                     ("crm_note_key", note_key)):
            if v is not None:
                identity.set_fact(db, lid, k, str(v), source="crm")
        return {"status": "ok", "deal_id": out.get("deal_id"), "deal_url": deal_url(out.get("deal_id"))}


def status(facts: dict) -> dict:
    """Для карточки лида в панели."""
    ok, why = eligible(facts)
    st = facts.get("crm_status") or ("pending" if ok else "skipped")
    return {"status": st, "why": None if ok else why, "deal_id": facts.get("crm_deal_id"),
            "deal_url": deal_url(facts.get("crm_deal_id")), "synced_at": facts.get("crm_synced_at"),
            "error": facts.get("crm_error") or None, "mode": get_settings().crm_mode}


def after_turn(lead_id: int) -> None:
    """Вызывается после ответа лиду. В фоне, чтобы не задерживать ответ."""
    if get_settings().crm_inline:
        sync_lead(lead_id)
        return
    fut = _pool.submit(copy_context().run, sync_lead, lead_id)
    fut.add_done_callback(lambda f: f.exception() and log.error("crm background sync crashed: %s", f.exception()))
