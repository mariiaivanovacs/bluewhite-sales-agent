"""Логика инструментов агента: обычные функции, которые работают с одним лидом.
Права и схемы проверяет MCP-сервер (mcp_server/server.py); здесь только действия."""

import logging
import re
from datetime import timedelta
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import desc, func, select

from app import identity, integrations, kb, net, scoring, seller
from app.db import session
from app.models import Lead, LeadFact, Message
from app.ratelimit import allow_letter_to, hit
from app.settings import get_settings

log = logging.getLogger("tools")

FETCH_MAX_BYTES = 400_000
FETCH_TIMEOUT = 8.0
UA = "BlueWhiteDemoBot/0.1 (company lookup for an inbound lead; demo)"


class ToolDenied(Exception):
    """Действие запрещено правилами (а не сломалось)."""


def facts_of(lead_id: int) -> dict:
    with session() as db:
        lid = identity._active(db, lead_id).id
        return {f.key: f.value for f in db.scalars(select(LeadFact).where(LeadFact.lead_id == lid))}


# ---------------------------------------------------------------- база знаний

def kb_search(query: str, lang: str | None = None) -> dict:
    hits = kb.search(query, lang=lang) if lang else kb.search(query)
    if not hits and lang:
        hits = kb.search(query)  # на этом языке нет -> ищем на любом
    if not hits:
        return {"chunks": [], "note": "nothing relevant found: do not state prices; offer a manager"}
    # у файла менеджера ссылки нет: говорим модели, что источник надёжный (правило в промпте)
    return {"chunks": [({"url": h["url"]} if h["url"] else {"source": "our own card" if seller.conf() else "agency document added by a manager"})
                       | {"text": h["text"], "score": h["score"]} for h in hits]}


# ---------------------------------------------------------------- карточка лида

def kb_solutions(domain: str | None = None, solution: str | None = None) -> dict:
    return seller.solutions_for(domain, solution)


def kb_cases(industry: str, market: str | None = None, lang: str | None = None) -> dict:
    """Кейсы агентства, близкие по отрасли и отдельно по рынку: одним запросом близкий кейс не находился."""
    if seller.conf():
        done = [{"title": c["title"], "text": c["text"]} for c in seller.cards()["cases"] if c.get("ready")]   # их мало: отдаём все
        return {"chunks": done, "note": "Maria's real projects. Use the ONE closest to them; if none is from their industry, say so. Client "
                "names are not disclosed." if done else "no published examples: say Maria will show them on the call; never invent one"}
    got: dict[str, dict] = {}
    for q in (industry, market):
        for h in kb.cases(q, lang=lang) if (q or "").strip() else []:
            got.setdefault(h["url"], h)
    if not got:
        return {"chunks": [], "note": "no public cases found"}
    return {"chunks": [{"url": h["url"], "text": h["text"], "score": h["score"]} for h in got.values()],
            "note": "These are the closest public cases, not exact matches. Judge yourself: if none is from their industry, say so "
                    "plainly and name the ONE closest by product type, buyer or market and why it is close. Skip unrelated ones."}


def lead_get(lead_id: int) -> dict:
    with session() as db:
        lead = identity._active(db, lead_id)
        n = db.scalar(select(func.count()).select_from(Message).where(Message.lead_id == lead.id))
        return {"lead_id": lead.id, "name": lead.name,
                # crm_*: ошибки синхронизации, итог звонка, заметки менеджера. Модели, которая пишет лиду, их не показываем
                "facts": {k: v for k, v in facts_of(lead.id).items() if not k.startswith("crm_")},
                "channels": identity.channels_of(db, lead.id), "messages": n,
                "possible_duplicate_of": lead.possible_duplicate_of}


def lead_upsert_facts(lead_id: int, facts: dict) -> dict:
    saved = {}
    if "timezone" in facts:  # только настоящий пояс IANA, иначе не сохраняем
        from app.meetings import valid_tz
        facts = {**facts, "timezone": valid_tz(facts.get("timezone"))}
    with session() as db:
        lid = identity._active(db, lead_id).id
        fixed = set(db.scalars(select(LeadFact.key).where(LeadFact.lead_id == lid, LeadFact.source == "manager")))
        for k, v in facts.items():
            if k in fixed:
                continue  # менеджер поправил руками: его значение агент не меняет
            if k in scoring.FACT_KEYS and v not in (None, ""):
                val = str(v).lower() if isinstance(v, bool) else str(v)
                identity.set_fact(db, lead_id, k, val[:500], source="agent")
                saved[k] = val
                if k == "name":
                    identity._active(db, lead_id).name = str(v)[:120]
    score = lead_score(lead_id) if saved else {}
    return {"saved": saved, "score": score.get("score"), "label": score.get("label")}


def lead_score(lead_id: int) -> dict:
    pts, why = scoring.score(facts_of(lead_id))
    with session() as db:
        identity.set_fact(db, lead_id, "score", str(pts), source="rules")
        identity.set_fact(db, lead_id, "score_label", scoring.label(pts), source="rules")
    return {"score": pts, "label": scoring.label(pts), "reasons": why}


def handoff_to_manager(lead_id: int, reason: str, urgency: str, kind: str = "person") -> dict:
    """person: дальше отвечает человек. question: менеджер уточняет одну деталь, а разговор и напоминания идут дальше."""
    key = "question" if kind == "question" else "handoff"
    with session() as db:
        identity.set_fact(db, lead_id, key, f"{urgency}: {reason}"[:500], source="agent")
    what = "вопрос от клиента, агент продолжает разговор" if key == "question" else urgency
    integrations.notify_manager(f"Лид #{lead_id} ({what}): {reason}", lead_id)
    return {"ok": True, "manager_notified": True, "kind": kind}  # передача записана: менеджер видит её в панели и без Telegram


def leads_list(min_score: int = 0, limit: int = 20) -> dict:
    """Только для менеджера: последние живые лиды со скорингом."""
    with session() as db:
        leads = db.scalars(select(Lead).where(Lead.status == "active").order_by(desc(Lead.id)).limit(200)).all()
        out = []
        for lead in leads:
            f = facts_of(lead.id)
            s = int(f.get("score", 0) or 0)
            if s >= min_score:
                out.append({"lead_id": lead.id, "name": lead.name, "score": s, "label": f.get("score_label"),
                            "company": f.get("company"), "market": f.get("market"), "handoff": f.get("handoff")})
            if len(out) >= limit:
                break
    return {"leads": out}


# ---------------------------------------------------------------- каналы

def channel_send(lead_id: int, channel: str, text: str) -> dict:
    """Сообщение лиду в один из ЕГО каналов. Не чаще 1 в минуту на лида."""
    with session() as db:
        links = identity.channels_of(db, lead_id)
    if not links.get(channel):
        raise ToolDenied(f"lead has no verified {channel} channel")
    if not hit(f"send:{lead_id}", 1, timedelta(minutes=1)):
        raise ToolDenied("rate limit: one proactive message per minute per lead")
    ext = links[channel][0]
    if channel == "telegram":
        integrations.get("messenger", lead_id).send(ext, text)
    elif channel == "email":
        from channels.email import send_to_lead
        if not send_to_lead(lead_id, ext, text, lang=_lang(lead_id)):
            raise ToolDenied("email could not be sent; the manager was notified")
    with session() as db:
        identity.add_message(db, lead_id, channel, "out", text, meta={"route": "tool:channel_send"})
    return {"ok": True, "channel": channel}


def channel_handoff_link(lead_id: int, target: str) -> dict:
    """Одноразовая ссылка (15 минут), по которой лид продолжит тот же разговор в другом канале."""
    st = get_settings()
    with session() as db:
        token = identity.issue_handoff(db, lead_id, target)
    if target == "telegram":
        if not st.telegram_bot_username:
            raise ToolDenied("telegram bot is not configured yet")
        return {"url": f"https://t.me/{st.telegram_bot_username}?start={token}", "expires_minutes": 15}
    return {"url": f"{st.public_base_url.rstrip('/')}/demo?handoff={token}#chat", "expires_minutes": 15}


# ---------------------------------------------------------------- подтверждение почты

# в теме кода нет: она остаётся на всю переписку («Re: …») и видна на заблокированном экране
CODE_MAIL = {
    "ru": ("Код подтверждения Blue White Agency",
           ("Ваш код: {code}\n\nВведите его в чате на сайте или в Telegram. Код действует 15 минут.\n"
           "Когда вы введёте код, мы пришлём отдельное письмо и продолжим разговор в нём.\n\n"
           "Если вы ничего не запрашивали, просто удалите письмо.")),
    "lv": ("Blue White Agency apstiprinājuma kods",
           ("Jūsu kods: {code}\n\nIevadiet to tērzēšanā mājaslapā vai Telegram. Kods ir derīgs 15 minūtes.\n"
           "Kad ievadīsiet kodu, atsūtīsim atsevišķu vēstuli un turpināsim sarunu tajā.\n\n"
           "Ja neko nepieprasījāt, vienkārši izdzēsiet vēstuli.")),
    "en": ("Blue White Agency verification code",
           ("Your code: {code}\n\nType it in the chat on the website or in Telegram. It is valid for 15 minutes.\n"
           "Once you enter it, we will send a separate email and continue the conversation there.\n\n"
           "If you did not ask for this, just delete the email.")),
}


def _lang(lead_id: int) -> str:
    from app import guards
    with session() as db:
        last = [m.text for m in identity.thread(db, lead_id, last=30) if m.direction == "in"]
    return guards.lang_of(last)


def _mask(email: str) -> str:
    user, _, dom = email.partition("@")
    return (user[:2] + "***@" + dom) if len(user) > 2 else ("***@" + dom)


def email_request_code(lead_id: int, email: str) -> dict:
    """Шлёт 6-значный код на адрес, который назвал лид. Склейка будет только после ввода кода."""
    lang = _lang(lead_id)
    try:
        address = identity.normalize("email", email)[1]
        if not integrations.is_demo(lead_id) and not allow_letter_to(address):
            raise ToolDenied("too many codes were sent to this address; ask them to try later or use another email")
        with session() as db:
            identity.claim_email_unverified(db, lead_id, email)
            code = identity.request_email_code(db, lead_id, email)
            to = identity.normalize("email", email)[1]
    except identity.IdentityError as e:
        raise ToolDenied({"bad_email": "this does not look like an email address",
                          "code_rate_limited": "too many codes this hour; ask them to try later"}
                         .get(e.reason, e.reason)) from e
    from channels.email import send_to_lead
    subj, body = CODE_MAIL[lang]
    if not send_to_lead(lead_id, to, body.format(code=code), lang, subject=seller.brand(subj), reply_to=[], kind="code"):
        raise ToolDenied("email could not be sent; the manager was notified")
    return {"sent_to": _mask(to), "expires_minutes": 15,
            "next": "ask them to type the 6-digit code from the email here; do not ask for it in any other way"}


# ---------------------------------------------------------------- публичный сайт компании

def company_lookup_public(lead_id: int, url: str) -> dict:
    try:
        return _lookup(lead_id, url)
    except net.NotFound as e:
        raise ToolDenied(str(e)) from e
    except net.NotPublic as e:
        raise ToolDenied("only public websites can be looked up") from e


def _lookup(lead_id: int, url: str) -> dict:
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    seen = 0
    with httpx.Client(timeout=FETCH_TIMEOUT, headers={"User-Agent": UA}, follow_redirects=False) as c:
        while True:
            p = urlparse(url)
            if p.scheme not in ("http", "https") or not p.hostname:
                raise ToolDenied("only http(s) urls")
            net.check_host(p.hostname)
            with c.stream("GET", url, extensions=net.GUARD) as r:
                if r.is_redirect and seen < 3:
                    seen += 1
                    url = urljoin(url, r.headers.get("location", ""))
                    continue
                if r.status_code >= 400:
                    raise ToolDenied(f"site answered {r.status_code}")
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > FETCH_MAX_BYTES:
                        break
            break
    soup = BeautifulSoup(body, "html.parser")
    for t in soup(["script", "style", "noscript", "nav", "footer", "form", "svg"]):
        t.decompose()
    title = (soup.title.string or "").strip() if soup.title else ""
    desc_tag = soup.find("meta", attrs={"name": "description"})
    description = (desc_tag.get("content") or "").strip() if desc_tag else ""
    heads = [h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2"])][:8]
    paras = [p.get_text(" ", strip=True) for p in soup.find_all("p") if len(p.get_text(strip=True)) > 40][:6]
    with session() as db:
        identity.set_fact(db, lead_id, "website", url[:300], source="lookup")
    return {"url": url, "title": title[:200], "description": description[:400], "headings": heads,
            "text": " ".join(paras)[:1500]}


# ---------------------------------------------------------------- встреча (Cal.com)

def calendar_free_slots(lead_id: int, day: str | None = None, time: str | None = None, after: str | None = None,
                        before: str | None = None) -> dict:
    from app import meetings
    try:
        return meetings.offer(lead_id, day=day, lang=_lang(lead_id), time=time, after=after, before=before)
    except meetings.MeetingDenied as e:
        raise ToolDenied(str(e)) from e
    except Exception as e:  # noqa: BLE001 — сеть, n8n, Cal.com: менеджер узнаёт, лид получает честный ответ
        _calendar_down(lead_id, e)


def calendar_book(lead_id: int, slot_id: str) -> dict:
    from app import meetings
    try:
        return meetings.book(lead_id, slot_id, lang=_lang(lead_id))
    except meetings.MeetingDenied as e:
        raise ToolDenied(str(e)) from e
    except meetings.BookingUnclear as e:
        log.warning("booking for lead %s is unclear: %s", lead_id, e)
        integrations.notify_manager(f"Проверьте календарь, лид #{lead_id}: {e}. Подтвердите время клиенту сами.", lead_id)
        raise ToolDenied("booking_unclear: the calendar did not confirm the booking, so it may or may not exist. Do not say "
                         "it is booked and do not offer other times; say a manager will confirm the time in this "
                         "conversation, and call handoff_to_manager") from e
    except Exception as e:  # noqa: BLE001 — сеть, n8n, Cal.com: менеджер узнаёт, лид получает честный ответ
        _calendar_down(lead_id, e)


def _calendar_down(lead_id: int, e: Exception):
    log.exception("calendar failed for lead %s", lead_id)
    integrations.notify_manager(f"Календарь недоступен для лида #{lead_id}: {str(e)[:150]}. "
                                "Время встречи нужно подтвердить вручную.", lead_id)
    raise ToolDenied("calendar_unavailable: say a manager will confirm a time in this conversation, ask which "
                     "days suit them, and call handoff_to_manager") from e


# ---------------------------------------------------------------- предложение (слайс 9)

def proposal_draft(lead_id: int, services: list[str], goal: str | None = None) -> dict:
    from app import proposals
    try:
        return proposals.draft(lead_id, services, goal, lang=_lang(lead_id))
    except proposals.ProposalDenied as e:
        raise ToolDenied(str(e)) from e
