"""Почтовый канал: письма лиду и приём ответов (опрос ящика раз в 2 минуты).

Куда попадает входящее письмо:
  1. отправитель не прошёл проверку подлинности (SPF/DKIM/DMARC)  -> не принимаем (чужой From подделать легко);
  2. автоответ, рассылка, наш же адрес, mailer-daemon               -> записываем, но не отвечаем (без петель);
  3. адрес уже привязан к лиду                                      -> в ленту этого лида;
  4. ответ в нашей цепочке С ТОГО ЖЕ адреса, куда мы писали          -> адрес доказан, привязываем к этому лиду;
  5. ответ в нашей цепочке с ДРУГОГО адреса (переслали коллеге)      -> новый лид + пометка «возможный дубль»,
                                                                       в чужую ленту не попадает;
  6. новое письмо с нового адреса                                   -> новый лид из почты.
"""

import hashlib
import logging
import re
import time
import uuid
from email.header import decode_header, make_header
from email.message import EmailMessage as Mime
from email.message import Message as MimeMessage
from email.utils import make_msgid, parseaddr

from bs4 import BeautifulSoup
from sqlalchemy import select

from app import agent, guards, identity, integrations, letters, seller
from app.db import session
from app.models import EmailMessage
from app.settings import get_settings
from app.trace import span

log = logging.getLogger("email")
SIGNATURE = {
    "ru": "\n\n—\nАссистент Blue White Agency (ИИ). Демо Марии Ивановой, не официальный продукт Blue White.",
    "lv": "\n\n—\nBlue White Agency asistents (MI). Marijas Ivanovas demo, nav oficiāls Blue White produkts.",
    "en": "\n\n—\nBlue White Agency assistant (AI). A demo by Maria Ivanova, not an official Blue White product.",
}
SUBJECT = {"ru": "Blue White Agency: ваш запрос", "lv": "Blue White Agency: Jūsu pieprasījums", "en": "Blue White Agency: your request"}
ROBOT_SENDERS = re.compile(r"^(mailer-daemon|postmaster|no-?reply|do-?not-?reply|bounce)", re.IGNORECASE)
QUOTE_START = re.compile(r"^(>|On .+ wrote:|.+ (пишет|написал[а]?):$|-{2,} ?Original Message|From: .+)", re.IGNORECASE)
MAX_BODY = 4000
UNFINISHED = ("received", "error")   # письмо у нас есть, но ответа на него ещё не было
MAX_TRIES = 3
_tries: dict[str, int] = {}          # сколько раз подряд письмо не удалось разобрать


# ---------------------------------------------------------------- исходящие

def _thread_ids(lead_id: int) -> list[str]:
    with session() as db:
        return list(db.scalars(select(EmailMessage.message_id).where(EmailMessage.lead_id == lead_id)
                               .order_by(EmailMessage.created_at)))


def send_to_lead(lead_id: int, to: str, body: str, lang: str = "ru", subject: str | None = None,
                 reply_to: list[str] | None = None, kind: str = "reply") -> str | None:
    """Отправить письмо лиду в его цепочке: текст и та же версия с оформлением (kind, app/letters.py). Сбой не теряется: трасса + сообщение менеджеру."""
    refs = reply_to if reply_to is not None else _thread_ids(lead_id)
    subj = subject or seller.brand(SUBJECT.get(lang, SUBJECT["en"]))
    if refs and not subj.lower().startswith("re:"):
        subj = "Re: " + subj
    with span("channel", "email_send", lead_id=lead_id, channel="email") as s:
        sign = seller.brand(SIGNATURE.get(lang, SIGNATURE["en"]))
        full = letters.plain(body) + sign
        try:
            res = integrations.get("mailer", lead_id).send(to, subj, full, reply_to_ids=refs or None,
                                                             html=letters.html(kind, lang, subj, body, sign))
        except Exception as e:
            s.status = "error"
            s.data["error"] = type(e).__name__
            log.exception("email to lead %s failed", lead_id)
            integrations.notify_manager(f"Не ушло письмо лиду #{lead_id}: {type(e).__name__}", lead_id)
            with session() as db:
                db.add(EmailMessage(message_id=f"<failed-{uuid.uuid4().hex}@bw>", lead_id=lead_id, direction="out",
                                    address=to.lower(), subject=subj, body=full, status="failed"))
            return None
        with session() as db:
            db.add(EmailMessage(message_id=res["message_id"], lead_id=lead_id, direction="out", address=to.lower(),
                                subject=subj, body=full, in_reply_to=refs[-1] if refs else None))
        return res["message_id"]


# ---------------------------------------------------------------- входящие

def _addr(m: MimeMessage) -> str:
    return parseaddr(m.get("From", ""))[1].strip().lower()


def _authenticated(m: MimeMessage, addr: str) -> bool:
    """Gmail пишет результат проверки в Authentication-Results. Нужен dmarc=pass или spf/dkim=pass для домена."""
    res = " ".join(m.get_all("Authentication-Results") or []).lower()
    if "dmarc=pass" in res:
        return True
    domain = addr.split("@")[-1]
    return bool(re.search(rf"(spf=pass[^;]*{re.escape(domain)}|dkim=pass[^;]*{re.escape(domain)})", res))


def _is_robot(m: MimeMessage, addr: str) -> str | None:
    st = get_settings()
    if addr and addr in (st.mail_address.lower(), st.mail_alias.lower()):
        return "own_address"
    if ROBOT_SENDERS.match(addr.split("@")[0]):
        return "robot_sender"
    if (m.get("Auto-Submitted", "no").lower() != "no" or m.get("X-Autoreply") or m.get("X-Autorespond")
            or m.get("Precedence", "").lower() in ("bulk", "list", "junk", "auto_reply")):
        return "auto_reply"
    if m.get("List-Id") or m.get("List-Unsubscribe"):
        return "mailing_list"
    return None


def _body(m: MimeMessage) -> str:
    plain = html = None
    for part in (m.walk() if m.is_multipart() else [m]):
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        ctype = part.get_content_type()
        try:
            text = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
        except (AttributeError, LookupError):
            continue
        if ctype == "text/plain" and plain is None:
            plain = text
        elif ctype == "text/html" and html is None:
            html = BeautifulSoup(text, "html.parser").get_text("\n")
    return plain if plain is not None else (html or "")


def strip_quoted(text: str) -> str:
    """Только новое: без цитаты прошлых писем и без подписи после «-- »."""
    out = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if QUOTE_START.match(line.strip()) or line.strip() == "--":
            break
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _msg_id(m: MimeMessage, addr: str, body: str) -> str:
    mid = (m.get("Message-ID") or "").strip()
    if mid:
        return mid[:300]
    return f"<nomid-{hashlib.sha256((addr + (m.get('Date') or '') + body).encode()).hexdigest()[:32]}>"


def _subject(m: MimeMessage) -> str:
    """Тема без карт и паролей: она сохраняется и возвращается отправителю в «Re: …»."""
    raw = str(m.get("Subject") or "")
    try:
        raw = str(make_header(decode_header(raw)))  # «=?utf-8?B?…?=» -> обычный текст, иначе проверять нечего
    except (LookupError, ValueError):
        pass                                        # неизвестная кодировка: оставляем как пришло
    raw = " ".join(raw.encode("utf-8", "replace").decode().replace("\x00", "").split())
    return guards.redact_sensitive(raw)[0]


def _refs(m: MimeMessage) -> list[str]:
    raw = " ".join(filter(None, [m.get("References"), m.get("In-Reply-To")]))
    return re.findall(r"<[^<>\s]+>", raw)


def _remember(mid: str, addr: str, m: MimeMessage, body: str, status: str, lead_id: int | None,
              simulated: bool) -> None:
    refs = _refs(m)
    with session() as db:
        db.add(EmailMessage(message_id=mid, lead_id=lead_id, direction="in", address=addr or "?",
                            subject=_subject(m)[:300], body=guards.redact_sensitive(body)[0][:20000],
                            in_reply_to=refs[-1] if refs else None, status=status, simulated=simulated))


def fake_letter(sender: str, subject: str | None, body: str, reply_to: str | None = None,
                authenticated: bool = True) -> MimeMessage:
    """Письмо «от лида» для демо: дальше оно идёт через тот же разбор, что и настоящее."""
    dom = sender.split("@")[1]
    verdict = "pass" if authenticated else "fail"
    m = Mime()
    m["From"] = sender
    m["To"] = get_settings().mail_address or "demo-mailbox@bluewhite.demo"
    if reply_to:
        m["In-Reply-To"] = reply_to
        m["References"] = reply_to
    m["Subject"] = subject or "(no subject)"
    m["Message-ID"] = make_msgid(domain=dom)
    m["Authentication-Results"] = f"demo; dkim={verdict} header.i=@{dom}; spf={verdict} smtp.mailfrom={dom}"
    m.set_content(body)
    return m


def _answers_our_mail_to(m: MimeMessage, addr: str) -> bool:
    """Письмо с нашего же адреса считаем человеком, только если оно отвечает на наше письмо, ушедшее на этот адрес."""
    refs = _refs(m)
    if not refs:
        return False
    with session() as db:
        return bool(db.scalars(select(EmailMessage.message_id).where(
            EmailMessage.message_id.in_(refs), EmailMessage.direction == "out",
            EmailMessage.address == addr)).first())


def process(m: MimeMessage, llm=None, simulated: bool = False) -> str:
    """Разобрать одно входящее письмо. Возвращает, что с ним сделали (для трассы и тестов)."""
    addr = _addr(m)
    raw_body = _body(m)
    mid = _msg_id(m, addr, raw_body)
    with span("channel", "email_in", channel="email") as s:
        with session() as db:
            old = db.get(EmailMessage, mid)
            if old and old.status not in UNFINISHED:
                s.data["outcome"] = "duplicate"
                return "duplicate"
        if not addr or "@" not in addr:
            s.status, s.data["outcome"] = "blocked", "no_sender"
            _remember(mid, addr, m, raw_body, "skipped:no_sender", None, simulated)
            return "no_sender"
        robot = _is_robot(m, addr)
        if robot == "own_address" and _answers_our_mail_to(m, addr):
            robot = None   # демо: ящик агента = почта владельца; ответ на наше письмо этому адресу — живой человек
        if robot:
            s.data["outcome"] = robot
            _remember(mid, addr, m, raw_body, f"skipped:{robot}", None, simulated)
            return robot
        if not _authenticated(m, addr):
            s.status, s.data["outcome"] = "blocked", "not_authenticated"
            _remember(mid, addr, m, raw_body, "skipped:not_authenticated", None, simulated)
            integrations.notify_manager(f"Письмо от {addr} не прошло проверку подлинности, в разговор не добавлено.")
            return "not_authenticated"

        refs = _refs(m)
        with session() as db:
            known = identity.find_lead(db, "email", addr)
            ours = db.scalars(select(EmailMessage).where(EmailMessage.message_id.in_(refs),
                                                         EmailMessage.direction == "out")).all() if refs else []
            thread_lead = identity._active(db, ours[-1].lead_id).id if ours else None
            outcome = "known_address" if known else "new_lead"
            if not known and thread_lead:
                if any(o.address == addr for o in ours):  # ответил с того адреса, куда мы писали: адрес доказан
                    identity._link_proven(db, identity._active(db, thread_lead), "email", addr, "email_reply")
                    outcome = "thread_reply"
                else:
                    outcome = "other_address_in_thread"
        text = strip_quoted(raw_body)[:MAX_BODY]
        subject = _subject(m)
        if outcome == "new_lead" and subject and subject.lower() not in text.lower():
            text = f"{subject}\n\n{text}".strip()
        s.data.update(outcome=outcome, chars=len(text), refs=len(refs))

    if not old:  # сначала сохраняем письмо, потом думаем над ответом: сбой посередине его не потеряет
        _remember(mid, addr, m, raw_body, "received", None, simulated)
    r = agent.handle("email", addr, text, llm=llm)
    with session() as db:
        saved = db.get(EmailMessage, mid)
        saved.status, saved.lead_id = "ok", r.lead_id
        if outcome == "other_address_in_thread":
            lead = identity._active(db, r.lead_id)
            lead.possible_duplicate_of = thread_lead
    if outcome == "other_address_in_thread":
        integrations.notify_manager(f"Ответ в цепочке лида #{thread_lead} пришёл с другого адреса ({addr}). "
                                    f"Создан лид #{r.lead_id}, ленты не склеены.")
    reply_subj = subject if subject.lower().startswith("re:") else (f"Re: {subject}" if subject else None)
    if r.text:  # пусто: разговор ведёт человек
        send_to_lead(r.lead_id, addr, r.text, r.lang, subject=reply_subj, reply_to=refs + [mid])
    return outcome


def poll_once(llm=None) -> list[str]:
    results = []
    mailer = integrations.get("mailer")
    for m in mailer.fetch_unseen():
        try:
            results.append(process(m, llm=llm))
            _tries.pop(_key(m), None)
        except Exception as e:
            log.exception("email processing failed")
            results.append("error")
            if not _failed(m, e):
                continue           # остаётся новым в ящике: повторим при следующем опросе
        mailer.mark_seen([m])
    return results


def _key(m: MimeMessage) -> str:
    try:
        return _msg_id(m, _addr(m), _body(m))
    except Exception:  # noqa: BLE001 — кривой заголовок не должен останавливать остальные письма
        return f"<broken-{hashlib.sha256(m.as_bytes()).hexdigest()[:32]}>"


def _failed(m: MimeMessage, e: Exception) -> bool:
    """Менеджер узнаёт о письме сразу. True: попытки кончились, дальше отвечает человек."""
    key = _key(m)
    n = _tries[key] = _tries.get(key, 0) + 1
    last = n >= MAX_TRIES
    if n == 1 or last:
        integrations.notify_manager(f"Не удалось обработать письмо от {_addr(m) or 'неизвестного адреса'}, тема: "
                                    f"«{_subject(m)[:120]}» ({type(e).__name__}). "
                                    + ("Больше не пробую, ответьте на него вручную из почтового ящика." if last
                                       else "Попробую ещё раз через пару минут."))
    if last:
        _tries.pop(key, None)
        try:
            with session() as db:
                if (saved := db.get(EmailMessage, key)) and saved.status in UNFINISHED:
                    saved.status = "error"
        except Exception:
            log.exception("could not mark letter %s as failed", key)
    return last


def run() -> None:
    st = get_settings()
    log.info("polling %s every %s s", st.mail_alias or st.mail_address or "(mock inbox)", st.mail_poll_seconds)
    while True:
        try:
            done = poll_once()
            if done:
                log.info("processed: %s", done)
        except Exception:
            log.exception("poll failed")
        time.sleep(st.mail_poll_seconds)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run()


