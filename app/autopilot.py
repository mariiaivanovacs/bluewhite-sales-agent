"""Выключатели автономного режима и отметки «когда сделано». Всё в app_state: переживает перезапуск."""

import json
from datetime import UTC, datetime

from app import control

SWITCHES = ("followups", "digest", "demo")   # сначала всё выключено: напоминания уходят настоящим людям


def on(name: str) -> bool:
    return control.get(f"auto_{name}") == "1"


def switch(name: str, value: bool, by: str | None = None) -> None:
    if value and name == "demo" and not on("demo"):
        control.put("sim_slot", datetime.now(UTC).isoformat())  # пропущенные ночные часы не догоняем
    control.put(f"auto_{name}", "1" if value else "0", by)


def mark(key: str) -> datetime | None:
    raw = control.get(key)
    return datetime.fromisoformat(raw) if raw else None


def alive(now: datetime | None = None) -> bool:
    """Отдельный процесс jobs отмечается раз в минуту."""
    seen = mark("jobs_seen")
    return bool(seen and ((now or datetime.now(UTC)) - seen).total_seconds() < 180)


def get_list(key: str) -> list:
    return json.loads(control.get(key) or "[]")
