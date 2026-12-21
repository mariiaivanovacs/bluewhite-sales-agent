"""Кто пишет и куда склеивать. Главное правило: каналы склеиваются только по доказательству
(одноразовый токен перехода или код с почты). Совпадение email без кода не склеивает,
а только помечает «возможный дубль» для менеджера.

Все функции принимают открытую сессию БД; фиксирует транзакцию вызывающий код.
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from app.models import CHANNELS, ChannelLink, HandoffToken, Lead, LeadFact, Message, VerificationCode
from app.trace import span

HANDOFF_TTL = timedelta(minutes=15)
CODE_TTL = timedelta(minutes=15)
CODE_MAX_ATTEMPTS = 5
CODES_PER_LEAD_HOUR = 3


class IdentityError(Exception):
    """reason: token_invalid | token_used | token_expired | token_wrong_channel |
    code_missing | code_wrong | code_locked | code_rate_limited | bad_channel | bad_email"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _now() -> datetime:
    return datetime.now(UTC)


def normalize(channel: str, external_id: str) -> tuple[str, str]:
    if channel not in CHANNELS:
        raise IdentityError("bad_channel")
    ext = str(external_id).strip()
    if channel == "email":
        ext = ext.lower()
        if "@" not in ext or ext.startswith("@") or ext.endswith("@") or " " in ext:
            raise IdentityError("bad_email")
    if not ext:
        raise IdentityError("bad_channel")
    return channel, ext


def _active(db: Session, lead_id: int) -> Lead:
    """Лид по id; если он был склеен, идём по цепочке merged_into к живому."""
    lead = db.get(Lead, lead_id)
    seen = set()
    while lead.merged_into is not None and lead.id not in seen:
        seen.add(lead.id)
        lead = db.get(Lead, lead.merged_into)
    return lead


def find_lead(db: Session, channel: str, external_id: str) -> Lead | None:
    channel, ext = normalize(channel, external_id)
    link = db.scalar(select(ChannelLink).where(ChannelLink.channel == channel, ChannelLink.external_id == ext))
    return _active(db, link.lead_id) if link else None


def resolve_lead(db: Session, channel: str, external_id: str) -> Lead:
    """Найти лида по каналу или завести нового. Входящее письмо с адреса само доказывает адрес."""
    channel, ext = normalize(channel, external_id)
    lead = find_lead(db, channel, ext)
    if lead:
        return lead
    # два первых сообщения сразу (две вкладки): второе ждёт первое и находит уже созданного лида
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 8161))"), {"k": f"{channel}:{ext}"})
    lead = find_lead(db, channel, ext)
    if lead:
        return lead
    lead = Lead()
    db.add(lead)
    db.flush()
    db.add(ChannelLink(lead_id=lead.id, channel=channel, external_id=ext))
    db.flush()
    return lead


def add_message(db: Session, lead_id: int, channel: str, direction: str, text: str, meta: dict | None = None,
                created_at: datetime | None = None) -> Message:
    if direction not in ("in", "out"):
        raise ValueError("direction must be in|out")
    if channel not in CHANNELS:
        raise IdentityError("bad_channel")
    m = Message(lead_id=_active(db, lead_id).id, channel=channel, direction=direction, text=text, meta=meta or {})
    if created_at:
        m.created_at = created_at
    db.add(m)
    db.flush()
    return m


def thread(db: Session, lead_id: int, last: int | None = None) -> list[Message]:
    """Вся лента лида из всех каналов, по времени. last=N: только последние N."""
    lid = _active(db, lead_id).id
    q = select(Message).where(Message.lead_id == lid).order_by(Message.created_at.desc(), Message.id.desc())
    if last:
        q = q.limit(last)
    return list(reversed(db.scalars(q).all()))


def reply_channel(db: Session, lead_id: int) -> str | None:
    """Канал, где лид написал последним: туда и отвечаем."""
    lid = _active(db, lead_id).id
    return db.scalar(select(Message.channel).where(Message.lead_id == lid, Message.direction == "in")
                     .order_by(Message.created_at.desc(), Message.id.desc()).limit(1))


def channels_of(db: Session, lead_id: int) -> dict[str, list[str]]:
    lid = _active(db, lead_id).id
    out: dict[str, list[str]] = {}
    for link in db.scalars(select(ChannelLink).where(ChannelLink.lead_id == lid).order_by(ChannelLink.id)):
        out.setdefault(link.channel, []).append(link.external_id)
    return out


# --- склейка ---------------------------------------------------------------------------

def merge(db: Session, keep_id: int, drop_id: int, reason: str) -> Lead:
    """Перенести всё с drop на keep без потерь. Сообщения сохраняют своё время, лента остаётся по порядку.
    Факты: при совпадении ключа побеждает значение keep."""
    keep, drop = _active(db, keep_id), _active(db, drop_id)
    if keep.id == drop.id:
        return keep
    with span("identity", "merge", lead_id=keep.id, dropped=drop.id, reason=reason):
        db.execute(update(Message).where(Message.lead_id == drop.id).values(lead_id=keep.id))
        db.execute(update(ChannelLink).where(ChannelLink.lead_id == drop.id).values(lead_id=keep.id))
        from app.models import EmailMessage, Proposal
        db.execute(update(EmailMessage).where(EmailMessage.lead_id == drop.id).values(lead_id=keep.id))
        db.execute(update(Proposal).where(Proposal.lead_id == drop.id).values(lead_id=keep.id))
        open_ids = db.scalars(select(Proposal.id).where(Proposal.lead_id == keep.id,
                                                        Proposal.status.in_(("pending", "failed")))
                              .order_by(Proposal.id.desc())).all()
        if len(open_ids) > 1:  # открытое предложение у лида всегда одно: оставляем новое
            db.execute(update(Proposal).where(Proposal.id.in_(open_ids[1:])).values(status="replaced"))
        # пустое значение = факта нет (например, встреча отменена): оно не должно стереть живую встречу второго лида
        filled = select(LeadFact.key).where(LeadFact.lead_id == drop.id, LeadFact.value != "")
        db.execute(delete(LeadFact).where(LeadFact.lead_id == keep.id, LeadFact.value == "", LeadFact.key.in_(filled)))
        keep_keys = set(db.scalars(select(LeadFact.key).where(LeadFact.lead_id == keep.id)))
        for fact in db.scalars(select(LeadFact).where(LeadFact.lead_id == drop.id)).all():
            if fact.key in keep_keys:
                db.delete(fact)
            else:
                fact.lead_id = keep.id
        # старые токены и коды склеенного лида больше не действуют
        db.execute(update(HandoffToken).where(HandoffToken.lead_id == drop.id, HandoffToken.used_at.is_(None))
                   .values(used_at=_now()))
        db.execute(update(VerificationCode).where(VerificationCode.lead_id == drop.id,
                                                  VerificationCode.used_at.is_(None)).values(used_at=_now()))
        db.execute(update(Lead).where(Lead.possible_duplicate_of == drop.id).values(possible_duplicate_of=keep.id))
        db.execute(update(Lead).where(Lead.merged_into == drop.id).values(merged_into=keep.id))
        if keep.possible_duplicate_of in (drop.id, keep.id):
            keep.possible_duplicate_of = None
        keep.name = keep.name or drop.name
        keep.language = keep.language or drop.language
        keep.paused_at = keep.paused_at or drop.paused_at
        keep.demo = keep.demo if drop.demo else None   # склеили с настоящим: дальше это настоящий лид
        drop.status, drop.merged_into, drop.possible_duplicate_of = "merged", keep.id, None
        db.flush()
    return keep


def _link_proven(db: Session, lead: Lead, channel: str, ext: str, reason: str) -> Lead:
    """Канал доказан для lead: привязать; если он был у другого лида, склеить того в lead."""
    other = find_lead(db, channel, ext)
    if other is None:
        db.add(ChannelLink(lead_id=lead.id, channel=channel, external_id=ext))
        db.flush()
        return lead
    return merge(db, keep_id=lead.id, drop_id=other.id, reason=reason)


# --- переход по ссылке (веб -> Telegram, почта -> веб/Telegram) ------------------------

def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def issue_handoff(db: Session, lead_id: int, target_channel: str) -> str:
    if target_channel not in CHANNELS:
        raise IdentityError("bad_channel")
    raw = secrets.token_urlsafe(24)  # 32 символа, укладывается в лимит 64 для /start у Telegram
    db.add(HandoffToken(lead_id=_active(db, lead_id).id, token_hash=_sha(raw), target_channel=target_channel,
                        expires_at=_now() + HANDOFF_TTL))
    db.flush()
    return raw


def redeem_handoff(db: Session, raw: str, channel: str, external_id: str) -> Lead:
    """Погасить токен из нового канала. Гасится атомарно: два одновременных клика не пройдут оба."""
    channel, ext = normalize(channel, external_id)
    now = _now()
    lead_id = db.scalar(
        update(HandoffToken)
        .where(HandoffToken.token_hash == _sha(raw or ""), HandoffToken.used_at.is_(None),
               HandoffToken.expires_at > now, HandoffToken.target_channel == channel)
        .values(used_at=now).returning(HandoffToken.lead_id))
    if lead_id is None:
        tok = db.scalar(select(HandoffToken).where(HandoffToken.token_hash == _sha(raw or "")))
        reason = ("token_invalid" if tok is None else "token_used" if tok.used_at
                  else "token_wrong_channel" if tok.target_channel != channel else "token_expired")
        with span("identity", "handoff_rejected", channel=channel, reason=reason) as s:
            s.status = "blocked"
        raise IdentityError(reason)
    return _link_proven(db, _active(db, lead_id), channel, ext, reason=f"handoff:{channel}")


# --- код на почту ----------------------------------------------------------------------

def _code_hash(code: str, salt: str) -> str:
    return _sha(f"{salt}:{code}")


def request_email_code(db: Session, lead_id: int, email: str) -> str:
    """Выпустить 6-значный код на адрес. Вернуть код, чтобы Mailer его отправил. Прежние коды гаснут."""
    _, email = normalize("email", email)
    lead = _active(db, lead_id)
    recent = db.scalar(select(func.count()).select_from(VerificationCode)
                       .where(VerificationCode.lead_id == lead.id,
                              VerificationCode.expires_at > _now() - timedelta(hours=1) + CODE_TTL))
    if recent >= CODES_PER_LEAD_HOUR:
        raise IdentityError("code_rate_limited")
    db.execute(update(VerificationCode).where(VerificationCode.lead_id == lead.id,
                                              VerificationCode.used_at.is_(None)).values(used_at=_now()))
    code = f"{secrets.randbelow(10**6):06d}"
    salt = secrets.token_hex(8)
    db.add(VerificationCode(lead_id=lead.id, email=email, code_hash=f"{salt}${_code_hash(code, salt)}",
                            expires_at=_now() + CODE_TTL))
    db.flush()
    return code


def verify_email_code(db: Session, lead_id: int, code: str) -> Lead:
    """Проверить код, введённый в чате этого лида. Код другого лида здесь не действует."""
    lead = _active(db, lead_id)
    vc = db.scalar(select(VerificationCode)
                   .where(VerificationCode.lead_id == lead.id, VerificationCode.used_at.is_(None),
                          VerificationCode.expires_at > _now())
                   .order_by(VerificationCode.id.desc()).limit(1).with_for_update())
    if vc is None:
        raise IdentityError("code_missing")
    if vc.attempts >= CODE_MAX_ATTEMPTS:
        raise IdentityError("code_locked")
    salt, h = vc.code_hash.split("$", 1)
    if not hmac.compare_digest(h, _code_hash(str(code).strip(), salt)):
        vc.attempts += 1
        db.flush()
        with span("identity", "code_rejected", lead_id=lead.id, attempts=vc.attempts) as s:
            s.status = "blocked"
        raise IdentityError("code_locked" if vc.attempts >= CODE_MAX_ATTEMPTS else "code_wrong")
    vc.used_at = _now()
    return _link_proven(db, lead, "email", vc.email, reason="email_code")


def claim_email_unverified(db: Session, lead_id: int, email: str) -> Lead:
    """Лид назвал email без кода. Запоминаем как факт; если адрес уже у другого лида, помечаем дубль.
    Ничего не склеиваем и чужую переписку не показываем."""
    _, email = normalize("email", email)
    lead = _active(db, lead_id)
    set_fact(db, lead.id, "claimed_email", email, source="lead")
    owner = find_lead(db, "email", email)
    if owner and owner.id != lead.id:
        lead.possible_duplicate_of = owner.id
        db.flush()
    return lead


def set_fact(db: Session, lead_id: int, key: str, value: str, source: str | None = None) -> None:
    lid = _active(db, lead_id).id
    fact = db.scalar(select(LeadFact).where(LeadFact.lead_id == lid, LeadFact.key == key))
    if fact:
        fact.value, fact.source, fact.updated_at = value, source, _now()
    else:
        db.add(LeadFact(lead_id=lid, key=key, value=value, source=source))
    db.flush()
