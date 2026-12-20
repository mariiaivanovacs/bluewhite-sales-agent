"""Трасса: каждый шаг агента пишется в БД, в том числе при ошибке."""

import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar

from app.db import session
from app.models import Trace

log = logging.getLogger("trace")

# id одного хода агента: попадает в каждый шаг трассы, в вызовы инструментов и в ответ API
request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


class Span:
    def __init__(self) -> None:
        self.data: dict = {}
        self.model: str | None = None
        self.cost_usd: float | None = None
        self.status = "ok"


@contextmanager
def span(kind: str, name: str, lead_id: int | None = None, channel: str | None = None, **data):
    s = Span()
    s.data.update(data)
    rid = s.data.pop("request_id", None) or request_id.get()
    t0 = time.monotonic()
    err = None
    try:
        yield s
    except Exception as e:  # пишем и пробрасываем дальше, не глотаем
        s.status = "error"
        err = f"{type(e).__name__}: {e}"
        raise
    finally:
        try:
            with session() as db:
                db.add(Trace(
                    lead_id=lead_id, channel=channel, kind=kind, request_id=rid, name=name, status=s.status,
                    model=s.model, latency_ms=int((time.monotonic() - t0) * 1000),
                    cost_usd=s.cost_usd, data=s.data, error=err,
                ))
        except Exception:
            log.exception("trace write failed for %s/%s", kind, name)
