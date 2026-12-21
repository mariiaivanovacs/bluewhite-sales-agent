from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import JSON, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class Trace(Base):
    """Один шаг работы агента: вызов модели, инструмента, фильтра. Пишется даже при ошибке."""

    __tablename__ = "traces"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    lead_id: Mapped[int | None] = mapped_column(Integer, index=True)
    request_id: Mapped[str | None] = mapped_column(String(36), index=True)  # один ход агента
    channel: Mapped[str | None] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(30))  # llm | tool | filter | route | error | system
    name: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(20), default="ok")  # ok | error | blocked
    model: Mapped[str | None] = mapped_column(String(40))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)


class UsageLedger(Base):
    """Расход на LLM по дням: основа дневного лимита."""

    __tablename__ = "usage_ledger"
    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    model: Mapped[str] = mapped_column(String(40))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)


class RateEvent(Base):
    """Счётчик для лимитов по IP и по лиду."""

    __tablename__ = "rate_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(120), index=True)  # ip:1.2.3.4 | lead:42
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


# --- Слайс 1: лид, каналы, единая лента -------------------------------------------------

CHANNELS = ("web", "telegram", "email")


class Lead(Base):
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | merged
    merged_into: Mapped[int | None] = mapped_column(ForeignKey("leads.id"))
    possible_duplicate_of: Mapped[int | None] = mapped_column(ForeignKey("leads.id"))
    name: Mapped[str | None] = mapped_column(String(120))
    language: Mapped[str | None] = mapped_column(String(5))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # разговор ведёт человек
    demo: Mapped[str | None] = mapped_column(String(40))  # сценарий симулятора; None = настоящий лид


class ChannelLink(Base):
    """Подтверждённая связь канала с лидом. Один внешний id принадлежит ровно одному лиду."""

    __tablename__ = "channel_links"
    __table_args__ = (UniqueConstraint("channel", "external_id", name="uq_channel_external"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))
    external_id: Mapped[str] = mapped_column(String(255))  # web session id | telegram user id | email
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Message(Base):
    """Одна лента на лида: сообщения всех каналов, порядок по created_at, id."""

    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_lead_time", "lead_id", "created_at", "id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    channel: Mapped[str] = mapped_column(String(20))
    direction: Mapped[str] = mapped_column(String(3))  # in | out
    text: Mapped[str] = mapped_column(Text)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)


class LeadFact(Base):
    __tablename__ = "lead_facts"
    __table_args__ = (UniqueConstraint("lead_id", "key", name="uq_lead_fact"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    key: Mapped[str] = mapped_column(String(60))
    value: Mapped[str] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(20))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HandoffToken(Base):
    """Одноразовая ссылка перехода в другой канал. В базе только хэш токена."""

    __tablename__ = "handoff_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    target_channel: Mapped[str] = mapped_column(String(20))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VerificationCode(Base):
    """6-значный код на почту. В базе только хэш; ограничено число попыток."""

    __tablename__ = "verification_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    email: Mapped[str] = mapped_column(String(255))
    code_hash: Mapped[str] = mapped_column(String(100))  # соль$sha256
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --- Слайс 2: база знаний ----------------------------------------------------------------

EMBED_DIM = 1536  # text-embedding-3-small


class AppState(Base):
    """Переключатели из панели (app/control.py)."""

    __tablename__ = "app_state"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str | None] = mapped_column(String(40))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now())


class KbDocument(Base):
    """Документ или страница, которую добавил менеджер. Цены из него действуют после verified."""

    __tablename__ = "kb_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(300))
    source: Mapped[str] = mapped_column(String(500), unique=True)  # имя файла или адрес
    format: Mapped[str] = mapped_column(String(10))
    lang: Mapped[str] = mapped_column(String(5))
    content_hash: Mapped[str] = mapped_column(String(64))
    verified: Mapped[bool] = mapped_column(default=False)
    dropped_lines: Mapped[int] = mapped_column(Integer, default=0)  # строки, похожие на команды агенту
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KbChunk(Base):
    __tablename__ = "kb_chunks"
    __table_args__ = (UniqueConstraint("namespace", "content_hash", name="uq_kb_chunk"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    namespace: Mapped[str] = mapped_column(String(60), index=True)
    url: Mapped[str] = mapped_column(String(500))
    lang: Mapped[str] = mapped_column(String(5))
    kind: Mapped[str] = mapped_column(String(20))  # faq | service | case | blog
    title: Mapped[str] = mapped_column(String(300))
    chunk_index: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    tokens: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))
    embedding = mapped_column(Vector(EMBED_DIM))
    document_id: Mapped[int | None] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EmailMessage(Base):
    """Каждое письмо, которое мы отправили или приняли: по Message-ID склеиваем цепочки и не принимаем письмо дважды."""

    __tablename__ = "email_messages"
    message_id: Mapped[str] = mapped_column(String(300), primary_key=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id"), index=True)
    direction: Mapped[str] = mapped_column(String(3))  # in | out
    address: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    subject: Mapped[str | None] = mapped_column(String(300))
    body: Mapped[str | None] = mapped_column(Text)
    in_reply_to: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(40), default="ok")  # ok | skipped:<why> | failed
    simulated: Mapped[bool] = mapped_column(default=False)        # «ответить как лид» из демо-ящика


class Proposal(Base):
    """Коммерческое предложение: черновик агента -> одобрение менеджера -> письмо лиду (docs/proposals.md)."""

    __tablename__ = "proposals"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|sent|failed|rejected|replaced
    lang: Mapped[str] = mapped_column(String(2), default="ru")
    services: Mapped[list] = mapped_column(JSON, default=list)   # id услуг из config/services.yaml
    goal: Mapped[str | None] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    monthly_eur: Mapped[int] = mapped_column(Integer, default=0)
    once_eur: Mapped[int] = mapped_column(Integer, default=0)
    flags: Mapped[list] = mapped_column(JSON, default=list)      # budget_below_price | no_email
    edited: Mapped[bool] = mapped_column(default=False)
    decided_by: Mapped[str | None] = mapped_column(String(40))   # panel | telegram
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_message_id: Mapped[str | None] = mapped_column(String(300))
    error: Mapped[str | None] = mapped_column(Text)
