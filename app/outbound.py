"""Сообщение лиду по нашей инициативе (ответ менеджера, напоминание) в один из его каналов."""

import logging

from app import integrations
from app.settings import get_settings

log = logging.getLogger("outbound")


class DeliveryError(RuntimeError):
    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


def deliver(lead_id: int, channel: str, links: dict, text: str, lang: str) -> None:
    if channel == "telegram":
        if integrations.is_demo(lead_id):
            integrations.get("messenger", lead_id).send(links["telegram"][0], text)
            return
        from channels.telegram import Bot
        token = get_settings().telegram_bot_token
        if not token or not links.get("telegram"):
            raise DeliveryError("The Telegram bot is not connected.", 503)
        try:
            Bot(token).send(links["telegram"][0], text)
        except Exception as e:
            log.exception("message to lead %s failed", lead_id)
            raise DeliveryError("Telegram did not accept the message. Try again.") from e
    elif channel == "email":
        from channels import email as mail
        if not links.get("email") or not mail.send_to_lead(lead_id, links["email"][0], text, lang):
            raise DeliveryError("The email was not sent. Try again.")
    # web: виджет сам забирает новые сообщения
