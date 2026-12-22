"""Автономный режим: отдельный процесс (docker compose, сервис jobs). Запуск: python -m jobs

Каждая задача сама решает, пора ли ей: отметки лежат в базе, поэтому перезапуск ничего не теряет и не повторяет."""

import logging
import time
from datetime import UTC, datetime

from sqlalchemy import text

from app import autopilot, control, meetings, proposals, retention
from app.db import engine
from app.trace import span
from jobs import digest, followups, simulator

log = logging.getLogger("jobs")
LOCK = 7_600_000_001


def _safe(name: str, fn, *a) -> None:
    try:
        fn(*a)
    except Exception as e:
        log.exception("job %s failed", name)
        try:
            with span("job", f"{name}_failed", error=f"{type(e).__name__}: {str(e)[:200]}") as s:
                s.status = "error"
        except Exception:
            log.exception("could not record the failure of %s", name)


def minute(now: datetime) -> None:
    control.put("jobs_seen", now.isoformat(), "jobs")
    _safe("stuck_proposals", proposals.release_stuck, now)
    _safe("meetings", meetings.refresh_all, now)      # до напоминаний: отменённую встречу надо увидеть первой
    if autopilot.on("followups"):
        _safe("followup", followups.run, now)
    if autopilot.on("digest"):
        _safe("digest", digest.run, now)
    if now.minute == 17:
        _safe("demo_clean", simulator.clean, now)
    if now.hour == 3 and now.minute == 41:            # раз в сутки, ночью по UTC
        _safe("retention", retention.run, now)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    while True:
        try:
            with engine().connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
                if not lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK}):
                    log.warning("another jobs process is running, waiting")
                    time.sleep(30)
                    continue
                log.info("jobs started")
                last = None
                while True:
                    lock.execute(text("SELECT 1"))   # соединение с замком живо, иначе берём замок заново
                    now = datetime.now(UTC)
                    if last != now.replace(second=0, microsecond=0):
                        last = now.replace(second=0, microsecond=0)
                        _safe("minute", minute, now)
                    _safe("demo", simulator.run, now)
                    time.sleep(5)
        except Exception:
            log.exception("jobs loop: database problem, retry in 10 s")
            time.sleep(10)


if __name__ == "__main__":
    main()
