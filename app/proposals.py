"""Предложение лиду: черновик собирает код из каталога, отправляет только менеджер (docs/proposals.md).

Модель выбирает услуги и формулирует цель словами лида. Цены, этапы и сроки берутся из config/services.yaml,
поэтому в письме не может появиться цена, которой нет на сайте агентства."""

import logging
import re
from datetime import UTC, datetime, timedelta
from functools import cache
from itertools import combinations

import yaml
from sqlalchemy import func, select, text

from app import identity, integrations, meetings, prices
from app.db import session
from app.models import Lead, LeadFact, Message, Proposal
from app.settings import ROOT, get_settings
from app.trace import span

log = logging.getLogger("proposals")
NOISE = {"vendor_spam", "jobseeker"}
OPEN = ("pending", "failed")
STUCK_AFTER = timedelta(minutes=5)
MAYBE_SENT = "sending was interrupted: check in Demo mailbox whether the email went out before you press Retry"


class ProposalDenied(Exception):
    """Причина для модели или менеджера."""


@cache
def catalog() -> dict:
    return yaml.safe_load((ROOT / "config" / "services.yaml").read_text())


def _price_problem(bad: set) -> str:
    return "price does not match the price list for this service (euro only): " + ", ".join(
        f"{x:,}".replace(",", " ") for x in sorted(bad))


def _eur(n: int) -> str:
    return f"{n:,}".replace(",", " ") + " €"


def bad_prices(body: str, services: list[str]) -> set[int]:
    """Суммы, которых не может быть в этом письме: цена чужой услуги, цена не из прайса, неверный итог.
    В строке с названием услуги сверяем с ценой именно этой услуги; в строке без названия («Бюджет: …»)
    годятся цены выбранных и названных в письме услуг и их суммы (суммы считает код)."""
    chosen = [catalog()[s] for s in services if s in catalog()]
    about = frozenset().union(*(prices.services_in(c["name"]["en"]) for c in chosen))
    ok = {float(c["price_eur"]) for c in chosen}
    ok |= {float(sum(c["price_eur"] for c in chosen if c["unit"] == u)) for u in ("month", "once")}
    named: set[float] = set()
    unnamed, bad = [], set()
    for line in body.splitlines():
        for v, fits, own in prices.priced(line, about):
            if fits:
                named.add(v)
            elif own:
                bad.add(v)
            else:
                unnamed.append(v)
    ok |= named | {float(sum(c)) for n in range(2, len(named) + 1) for c in combinations(sorted(named), n)}
    return {int(v) if v == int(v) else v for v in bad | {v for v in unnamed if v not in ok} if v > 0}


def _clean_goal(goal: str | None, services: list[str]) -> str:
    """Цель без сумм не из прайса. Агент пишет её словами клиента вместе с бюджетом («до 2500 евро»), а такая сумма
    в письме выглядит как наша цена, и проверка не даёт его отправить."""
    parts = re.split(r"(?<=[,;.])\s+", (goal or "").strip()[:400])
    return " ".join(x for x in parts if not bad_prices(x, services)).rstrip(" ,;.")


def _facts(db, lid: int) -> dict:
    return {f.key: f.value for f in db.query(LeadFact).filter(LeadFact.lead_id == lid)}


def _int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _price_words(lang: str) -> tuple[str, str, str]:
    return {"en": ("from", "/month", "one-off"), "lv": ("no", " mēnesī", "vienreiz")}.get(lang, ("от", "/мес", "разово"))


def _total(lang: str, monthly: int, once: int) -> str:
    from_, month, one_off = _price_words(lang)
    return " + ".join(x for x in (f"{from_} {_eur(monthly)}{month}" if monthly else "", f"{_eur(once)} {one_off}" if once else "") if x)


def render(lang: str, name: str | None, facts: dict, services: list[str], goal: str | None) -> tuple[str, str, int, int]:
    def t(ru: str, en: str, lv: str) -> str:
        return {"en": en, "lv": lv}.get(lang, ru)

    chosen = [(sid, catalog()[sid]) for sid in services]
    monthly = sum(int(c["price_eur"]) for _, c in chosen if c["unit"] == "month")
    once = sum(int(c["price_eur"]) for _, c in chosen if c["unit"] == "once")
    weeks = max(int(c.get("setup_weeks", 2)) for _, c in chosen)
    who = facts.get("company") or (name if lang != "ru" else None)   # «для Ольга»: имя по-русски надо склонять
    subj = t("Предложение", "Proposal", "Piedāvājums") + (t(" для ", " for ", ": ") + who if who else "")
    hello = t("Здравствуйте", "Hello", "Labdien") + (f", {name}" if name and lang != "en" else f" {name}" if name else "")
    lines = [hello + t("!", ",", "!"), "",
             t("Спасибо за разговор. Ниже то, что мы предлагаем.", "Thank you for the conversation. Here is what we suggest.",
               "Paldies par sarunu. Zemāk ir mūsu piedāvājums.")]
    if goal := _clean_goal(goal, services):
        lines += ["", t("Цель: ", "Goal: ", "Mērķis: ") + goal + "."]
    from_, month, one_off = _price_words(lang)
    for _, c in chosen:
        lines += ["", f"{c['name'][lang]} — {from_} {_eur(int(c['price_eur']))}{month if c['unit'] == 'month' else ' ' + one_off}"]
        lines += [f"{i}. {x}" for i, x in enumerate(c["stages"][lang], 1)]
    lines.append("")
    lines.append(t("Бюджет: ", "Budget: ", "Budžets: ") + _total(lang, monthly, once) + ".")
    lines.append(t(f"Запуск: около {weeks} нед. с начала работ.", f"Launch: about {weeks} weeks from the start.",
                   f"Palaišana: aptuveni {weeks} ned. no darba sākuma."))
    lines.append("")
    lines.append(t("Цены из нашего публичного прайса; точный объём закрепим вместе на созвоне.",
                   "Prices are from our public price list; the final scope we fix together on a call.",
                   "Cenas ir no mūsu publiskā cenrāža; precīzu apjomu saskaņosim kopā zvana laikā."))
    lines.append("")
    if meetings.booked(facts) is not None:   # звонок уже назначен: день второй раз не спрашиваем
        lines.append(t("Следующий шаг: обсудим это на нашем созвоне. Вопросы можно задать и здесь, ответом на письмо.",
                       "Next step: we will go through it on our call. You can also ask questions here by replying.",
                       "Nākamais solis: pārrunāsim to mūsu zvanā. Jautājumus varat uzdot arī šeit, atbildot uz vēstuli."))
    else:
        lines.append(t("Следующий шаг: ответьте на это письмо, какой день удобен для созвона. Вопросы тоже можно задать здесь.",
                       "Next step: reply with a day that suits you for a call. You can ask questions here too.",
                       "Nākamais solis: atbildiet uz šo vēstuli, kurā dienā Jums būtu ērti sazvanīties. Jautājumus arī varat uzdot šeit."))
    return subj, "\n".join(lines), monthly, once


def draft(lead_id: int, services: list[str], goal: str | None = None, lang: str | None = None,
          notify: bool = True) -> dict:
    """notify=False: черновик создал сам менеджер в панели, писать ему об этом в Telegram незачем."""
    services = list(dict.fromkeys(s.strip() for s in services if s and s.strip()))[:2]
    unknown = [s for s in services if s not in catalog()]
    if not services or unknown:
        raise ProposalDenied(f"unknown service {unknown or services}; allowed: {', '.join(catalog())}")
    with session() as db:
        lid = identity._active(db, lead_id).id
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 7_500_000_000 + lid})
        facts = _facts(db, lid)
        if facts.get("lead_type") in NOISE:
            raise ProposalDenied("not a client: no proposal")
        lead = db.get(Lead, lid)
        lang = next((x for x in (lang, lead.language) if x in ("ru", "en", "lv")), "ru")
        name = lead.name or facts.get("name")
        subj, body, monthly, once = render(lang, name, facts, services, goal)
        flags = []
        budget = _int(facts.get("budget_eur_month"))
        if budget and monthly and budget < monthly:
            flags.append("budget_below_price")
        if not identity.channels_of(db, lid).get("email"):
            flags.append("no_email")
        for old in db.scalars(select(Proposal).where(Proposal.lead_id == lid, Proposal.status.in_(OPEN))):
            old.status = "replaced"                      # в работе всегда один черновик (случай 4)
        p = Proposal(lead_id=lid, lang=lang, services=services, goal=(goal or "")[:400] or None, subject=subj,
                     body=body, monthly_eur=monthly, once_eur=once, flags=flags)
        db.add(p)
        db.flush()
        pid = p.id
    if notify:
        _notify_manager(pid)
    return {"proposal_id": pid, "status": "pending_manager_review", "flags": flags,
            "next": ("A manager reviews it and sends it by email. Tell the person exactly that, in one sentence, "
                     "with no prices beyond what you already said. " +
                     ("They have no confirmed email yet: ask for it and call email_request_code." if "no_email" in flags
                      else ""))}


def _notify_manager(pid: int) -> None:
    """Карточка менеджеру в Telegram: что за клиент, что предлагаем, что будет после каждой кнопки."""
    with session() as db:
        p = db.get(Proposal, pid)
        lead = db.get(Lead, p.lead_id)
        facts = _facts(db, p.lead_id)
        emails = identity.channels_of(db, p.lead_id).get("email") or []
    who = facts.get("company") or lead.name or f"лид #{p.lead_id}"
    names = " + ".join(catalog()[s]["name"]["ru"] for s in p.services)
    money = " + ".join(x for x in (f"от {_eur(p.monthly_eur)}/мес" if p.monthly_eur else "",
                                   f"{_eur(p.once_eur)} разово" if p.once_eur else "") if x)
    budget = f"бюджет клиента {_eur(_int(facts.get('budget_eur_month')))}/мес" if facts.get("budget_eur_month") else ""
    to = None
    if emails:
        user, _, dom = emails[0].partition("@")
        to = f"{user[:2]}***@{dom}"
    lines = [f"🟡 Нужно ваше решение: предложение для {who}", "",
             f"Предлагаем: {names}, {money}"]
    if budget:
        lines.append(budget[0].upper() + budget[1:] + (" ⚠ ниже цены" if "budget_below_price" in p.flags else ""))
    lines.append(f"Почта клиента: {to} (подтверждена)" if to else "⚠ Почта клиента ещё не подтверждена: отправить пока нельзя, агент её запросит")
    lines += ["", "Что делают кнопки:",
              f"✅ Отправить — письмо ниже уйдёт клиенту{' на ' + to if to else ''}, в чат ему придёт короткое уведомление",
              "✏️ Поправить — пришлю текст, вы измените его прямо здесь, в чате",
              "✕ Не отправлять — клиенту ничего не уйдёт", "", f"— Текст письма{' (с вашей правкой)' if p.edited else ''} —", f"Тема: {p.subject}", "", p.body]
    integrations.notify_manager("\n".join(lines), p.lead_id, buttons=[
        ("✅ Отправить", f"prop:send:{pid}"), ("✏️ Поправить", f"prop:edit:{pid}"), ("✕ Не отправлять", f"prop:reject:{pid}")])


def for_edit(pid: int) -> dict:
    """Текст для правки в Telegram. Решённое предложение править нельзя."""
    with session() as db:
        p = db.get(Proposal, pid)
        if p is None:
            raise ProposalDenied("no such proposal")
        if p.status not in OPEN:
            raise ProposalDenied(f"proposal is {p.status}: nothing to edit")
        return {"lead_id": p.lead_id, "subject": p.subject, "body": p.body}


def save(pid: int, subject: str, body: str) -> dict:
    """Менеджер поправил текст. Цена вне прайса не сохраняется (случай 2)."""
    with session() as db:
        p = db.get(Proposal, pid, with_for_update=True)
        if p is None:
            raise ProposalDenied("no such proposal")
        if p.status not in OPEN:
            raise ProposalDenied(f"proposal is {p.status}: nothing to edit")
        bad = bad_prices(subject + "\n" + body, p.services)
        if bad:
            raise ProposalDenied(_price_problem(bad))
        p.subject, p.body, p.edited = subject.strip()[:300], body.strip()[:8000], True
    return {"ok": True}


def reject(pid: int, by: str) -> dict:
    with session() as db:
        p = db.get(Proposal, pid)
        if p is None or p.status not in OPEN:
            raise ProposalDenied("nothing to reject")
        p.status, p.decided_by, p.decided_at = "rejected", by, datetime.now(UTC)
    return {"ok": True, "status": "rejected"}


def send(pid: int, by: str) -> dict:
    """Одобрить и отправить. Повторное нажатие ничего не шлёт (случай 5)."""
    from channels.email import send_to_lead
    with session() as db:
        p = db.get(Proposal, pid, with_for_update=True)
        if p is None:
            raise ProposalDenied("no such proposal")
        if p.status == "sent":
            return {"ok": True, "status": "sent", "already": True}
        if p.status not in OPEN:
            raise ProposalDenied(f"proposal is {p.status}")
        bad = bad_prices(p.subject + "\n" + p.body, p.services)
        if bad:
            raise ProposalDenied(_price_problem(bad))
        emails = identity.channels_of(db, p.lead_id).get("email") or []
        if not emails:
            raise ProposalDenied("the lead has no confirmed email yet: the agent asks for it in the chat")
        p.status, p.decided_at = "sending", datetime.now(UTC)  # с этого времени считаем, не застряла ли отправка
        lid, lang, subj, body, to = p.lead_id, p.lang, p.subject, p.body, emails[0]
    with span("proposal", "send", lead_id=lid, proposal_id=pid, by=by) as s:
        error = "email was not sent: see Demo mailbox / traces; press Retry"
        try:
            mid = send_to_lead(lid, to, body, lang, subject=subj, reply_to=[], kind="proposal")
        except Exception:
            log.exception("sending proposal %s crashed", pid)
            mid, error = None, MAYBE_SENT
        s.status = "ok" if mid else "error"
    with session() as db:
        p = db.get(Proposal, pid)
        p.decided_by, p.decided_at = by, datetime.now(UTC)
        if not mid:
            p.status, p.error = "failed", error
            return {"ok": False, "status": "failed", "error": p.error}
        p.status, p.email_message_id, p.error = "sent", mid, None
        identity.add_message(db, lid, "email", "out", f"{subj}\n\n{body}",
                             meta={"route": "proposal", "proposal_id": pid, "approved_by": by})
        identity.set_fact(db, lid, "proposal_sent", f"{pid}|{','.join(p.services)}", source="proposals")
        services, monthly, once = list(p.services), p.monthly_eur, p.once_eur
    _tell_lead(lid, lang, to, services, monthly, once)
    try:
        from app import crm
        crm.after_turn(lid)
    except Exception:
        log.exception("crm after proposal failed")
    return {"ok": True, "status": "sent"}


def release_stuck(now: datetime | None = None) -> int:
    """Сервер перезапустили посреди отправки: предложение не должно навсегда остаться в «sending»."""
    old = (now or datetime.now(UTC)) - STUCK_AFTER
    with session() as db:
        stuck = db.scalars(select(Proposal).where(Proposal.status == "sending", func.coalesce(
            Proposal.decided_at, Proposal.created_at) < old).with_for_update(skip_locked=True)).all()
        for p in stuck:
            p.status, p.error = "failed", MAYBE_SENT
        found = [(p.id, p.lead_id) for p in stuck]
    for pid, lid in found:
        integrations.notify_manager(f"Отправка предложения #{pid} лиду #{lid} прервалась. Проверьте в панели, ушло ли "
                                    "письмо, и при необходимости нажмите Retry.", lid)
    return len(found)


def _tell_lead(lid: int, lang: str, to: str, services: list[str], monthly: int, once: int) -> None:
    """Короткая выжимка в канал, где лид пишет (случай 4 в плане: «в мессенджере у лида выжимка»)."""
    names = ", ".join(catalog()[x]["name"][lang] for x in services)
    money, (user, _, dom) = _total(lang, monthly, once), to.partition("@")
    mail = f"{user[:2]}***@{dom}: {names}, {money}"
    txt = {"en": f"We have sent the proposal to {mail}. Reply here or to the email with any questions.",
           "lv": f"Piedāvājums nosūtīts uz e-pastu {mail}. Jautājumus varat uzdot šeit vai atbildot uz vēstuli.",
           }.get(lang, f"Отправили предложение на почту {mail}. Вопросы можно задать здесь или ответом на письмо.")
    with session() as db:
        last = db.scalar(select(Message).where(Message.lead_id == lid, Message.direction == "in",
                                               Message.channel != "email")
                         .order_by(Message.created_at.desc(), Message.id.desc()).limit(1))
        if last is None:
            return
        ch = last.channel
        identity.add_message(db, lid, ch, "out", txt, meta={"route": "proposal_summary"})
        tg = identity.channels_of(db, lid).get("telegram") or []
    if ch == "telegram" and tg:
        try:
            from channels.telegram import Bot
            st = get_settings()
            if st.telegram_bot_token:
                Bot(st.telegram_bot_token).send(tg[0], txt)
        except Exception:
            log.exception("telegram summary to lead %s failed", lid)


def status_for_agent(facts_lead_id: int) -> str | None:
    """Строка для подсказки модели: что с предложением (случай 13)."""
    with session() as db:
        p = db.scalar(select(Proposal).where(Proposal.lead_id == facts_lead_id)
                      .order_by(Proposal.id.desc()).limit(1))
        if p is None or p.status == "replaced":
            return None
        return {"pending": "drafted, a manager is reviewing it; it will come by email",
                "failed": "drafted, a manager is reviewing it; it will come by email",
                "sent": "sent by email", "rejected": "not sent: the manager will follow up personally",
                "sending": "being sent by email"}.get(p.status)
