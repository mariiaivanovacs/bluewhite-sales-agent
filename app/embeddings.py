"""Эмбеддинги. OpenAI в работе, детерминированная заглушка в тестах (без сети и денег)."""

import hashlib
import math
import re
from datetime import UTC, datetime
from typing import Protocol

from app.db import session
from app.models import EMBED_DIM, UsageLedger
from app.settings import get_pricing, get_settings
from app.trace import span

MODEL = "text-embedding-3-small"


class Embedder(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...


class OpenAIEmbedder:
    def __init__(self, client=None) -> None:
        if client is None:
            from openai import OpenAI
            key = get_settings().openai_api_key
            if not key:
                raise RuntimeError("OPENAI_API_KEY не задан в .env")
            client = OpenAI(api_key=key, max_retries=2)
        self.client = client

    def embed(self, texts: list[str]) -> list[list[float]]:
        from app.llm import BudgetExceeded, spent_today
        if spent_today() >= get_settings().llm_daily_spend_limit_usd:
            raise BudgetExceeded("daily limit reached")
        out: list[list[float]] = []
        for i in range(0, len(texts), 100):
            batch = texts[i:i + 100]
            with span("embed", MODEL, n=len(batch)) as s:
                s.model = MODEL
                resp = self.client.embeddings.create(model=MODEL, input=batch)
                tokens = resp.usage.total_tokens
                usd = round(tokens * get_pricing()[MODEL]["input"] / 1_000_000, 8)
                s.cost_usd, s.data["tokens"] = usd, tokens
                with session() as db:
                    db.add(UsageLedger(day=datetime.now(UTC).date(), model=MODEL, input_tokens=tokens, cost_usd=usd))
                out.extend(d.embedding for d in sorted(resp.data, key=lambda d: d.index))
        return out


class FakeEmbedder:
    """Мешок слов, разложенный по хэшу в 1536 измерений. Похожие по словам тексты близки."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        vecs = []
        for t in texts:
            v = [0.0] * EMBED_DIM
            for w in re.findall(r"\w+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % EMBED_DIM] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            vecs.append([x / n for x in v])
        return vecs


def get_embedder() -> Embedder:
    """Есть ключ: настоящие эмбеддинги. Нет ключа: заглушка только в режиме mock, иначе ошибка."""
    st = get_settings()
    if st.openai_api_key:
        return OpenAIEmbedder()
    if st.integrations_mode == "mock":
        return FakeEmbedder()
    raise RuntimeError("OPENAI_API_KEY не задан, а INTEGRATIONS_MODE=live")
