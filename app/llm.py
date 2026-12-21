"""Клиент LLM (OpenAI Responses API): дневной лимит расходов, учёт стоимости по usage,
резервная модель, трасса каждого вызова.

Цикл с инструментами пишем сами: нужен человек в контуре для писем с ценой, своя трасса
каждого шага и три канала с общей памятью. store=False: OpenAI не хранит переписку лидов,
вся история у нас в базе.
"""

import logging
from datetime import UTC, datetime

import openai
from sqlalchemy import func, select

from app import control
from app.db import session
from app.models import UsageLedger
from app.settings import get_pricing, get_settings
from app.trace import span

log = logging.getLogger("llm")
RETRYABLE = (openai.APIConnectionError, openai.APITimeoutError, openai.InternalServerError, openai.RateLimitError)


class BudgetExceeded(RuntimeError):
    """Дневной лимит расходов исчерпан: агент встаёт на паузу и зовёт менеджера."""


def _u(usage, *path, default=0):
    cur = usage
    for p in path:
        cur = getattr(cur, p, None)
        if cur is None:
            return default
    return cur


def cost_of(model: str, usage) -> float:
    p = get_pricing()[model]
    inp = _u(usage, "input_tokens")
    cached = min(_u(usage, "input_tokens_details", "cached_tokens"), inp)
    out = _u(usage, "output_tokens")  # включает токены рассуждения
    usd = ((inp - cached) * p["input"] + cached * p["cached_input"] + out * p["output"]) / 1_000_000
    return round(usd, 6)


def spent_today() -> float:
    with session() as db:
        return float(db.scalar(select(func.coalesce(func.sum(UsageLedger.cost_usd), 0.0))
                               .where(UsageLedger.day == datetime.now(UTC).date())))


def _record(model: str, usage, usd: float) -> None:
    with session() as db:
        db.add(UsageLedger(
            day=datetime.now(UTC).date(), model=model,
            input_tokens=_u(usage, "input_tokens"), output_tokens=_u(usage, "output_tokens"),
            cache_read_tokens=_u(usage, "input_tokens_details", "cached_tokens"), cache_write_tokens=0,
            cost_usd=usd,
        ))


class LLM:
    def __init__(self, client: openai.OpenAI | None = None) -> None:
        st = get_settings()
        self.st = st
        self._client = client

    @property
    def client(self) -> openai.OpenAI:
        # создаём только когда нужен вызов: шаблонные ответы (атака, пауза, лимит) работают без ключа.
        # SDK сам повторяет запросы (max_retries=2); свой цикл повторов не пишем.
        if self._client is None:
            self._client = openai.OpenAI(api_key=self.st.openai_api_key or None, max_retries=2, timeout=60)
        return self._client

    def check_budget(self) -> None:
        if control.paused():
            raise BudgetExceeded("agent paused by admin")
        if spent_today() >= self.st.llm_daily_spend_limit_usd:
            raise BudgetExceeded(f"daily limit {self.st.llm_daily_spend_limit_usd} USD reached")

    def create(self, *, model: str | None = None, lead_id: int | None = None, channel: str | None = None,
               route: str = "primary", **kwargs):
        """Один вызов модели. kwargs = параметры responses.create (instructions, input, tools, reasoning, ...)."""
        self.check_budget()
        model = model or self.st.primary_model
        try:
            return self._call(model, lead_id, channel, route, kwargs)
        except RETRYABLE as e:
            if model == self.st.fallback_model:
                raise
            log.warning("primary %s failed (%s), falling back to %s", model, type(e).__name__, self.st.fallback_model)
            return self._call(self.st.fallback_model, lead_id, channel, f"{route}:fallback", kwargs)

    def _call(self, model: str, lead_id, channel, route: str, kwargs: dict):
        kwargs = dict(kwargs)
        kwargs.setdefault("max_output_tokens", 4000)
        kwargs.setdefault("store", False)
        with span("llm", route, lead_id=lead_id, channel=channel) as s:
            s.model = model
            resp = self.client.responses.create(model=model, **kwargs)
            usd = cost_of(model, resp.usage)
            s.cost_usd = usd
            s.data.update(status=resp.status,
                          input_tokens=_u(resp.usage, "input_tokens"), output_tokens=_u(resp.usage, "output_tokens"),
                          cached=_u(resp.usage, "input_tokens_details", "cached_tokens"),
                          reasoning=_u(resp.usage, "output_tokens_details", "reasoning_tokens"),
                          tool_calls=[o.name for o in resp.output if getattr(o, "type", "") == "function_call"])
            _record(model, resp.usage, usd)
            return resp
