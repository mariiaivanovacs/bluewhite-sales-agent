"""Внешние системы за интерфейсами. INTEGRATIONS_MODE=mock -> заглушки (тесты, локально),
live -> настоящие клиенты через n8n (слайсы 6-8)."""

from app.integrations.base import CRM, Calendar, Mailer, Messenger
from app.integrations.mock import MockCalendar, MockCRM, MockMailer, MockMessenger
from app.settings import get_settings

_mock = {"crm": MockCRM(), "calendar": MockCalendar(), "mailer": MockMailer(), "messenger": MockMessenger()}


_live: dict = {}


def is_demo(lead_id: int | None) -> bool:
    """Лид из симулятора: для него внешние системы всегда ненастоящие, что бы ни стояло в настройках."""
    if not lead_id:
        return False
    from app.db import session
    from app.models import Lead
    with session() as db:
        lead = db.get(Lead, lead_id)
        return bool(lead and lead.demo)


def get(name: str, lead_id: int | None = None):
    """lead_id передаём везде, где действие касается лида: так демо-лид не попадёт в настоящий календарь или CRM."""
    if is_demo(lead_id):
        return _mock[name]
    st = get_settings()
    if name == "mailer" and st.mail_mode == "gmail":  # почту можно включить раньше остальных интеграций
        if "mailer" not in _live:
            from app.integrations.gmail import GmailMailer
            _live["mailer"] = GmailMailer(st)
        return _live["mailer"]
    if name == "crm" and st.crm_mode == "n8n":
        if "crm" not in _live:
            from app.integrations.n8n_crm import N8nCRM
            _live["crm"] = N8nCRM(st)
        return _live["crm"]
    if name == "calendar" and st.calendar_mode == "n8n":
        if "calendar" not in _live:
            from app.integrations.n8n_calendar import N8nCalendar
            _live["calendar"] = N8nCalendar(st)
        return _live["calendar"]
    if name == "messenger" and st.messenger_mode == "telegram" and st.telegram_bot_token and st.manager_chat_id:
        if "messenger" not in _live:  # уведомления менеджеру в его Telegram, остальное может быть заглушкой
            from channels.telegram import TelegramMessenger
            _live["messenger"] = TelegramMessenger(st)
        return _live["messenger"]
    if st.integrations_mode == "mock":
        return _mock[name]
    raise NotImplementedError(f"live {name} arrives in its slice (see docs/BUILD_PLAN.md)")


__all__ = ["CRM", "Calendar", "Mailer", "Messenger", "get", "is_demo"]
