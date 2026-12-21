from typing import Protocol


class CRM(Protocol):
    def sync(self, payload: dict) -> dict:
        """Создать или обновить контакт и сделку (и заметку, если есть). Вернуть contact_id, deal_id, note_id."""
        ...


class Calendar(Protocol):
    def free_slots(self, start: str, end: str, tz: str) -> list[str]:
        """Свободные начала встреч (ISO со смещением) с даты start по end включительно (YYYY-MM-DD)."""
        ...

    def book(self, start: str, name: str, email: str, tz: str, lang: str, notes: str) -> dict:
        """Забронировать. Вернуть uid, start, meeting_url. Слот занят -> SlotTaken."""
        ...


class SlotTaken(Exception):
    """Время уже занято (кто-то успел раньше или расписание изменилось)."""


class Mailer(Protocol):
    def send(self, to: str, subject: str, body: str, thread_id: str | None = None,
             reply_to_ids: list[str] | None = None, html: str | None = None) -> dict: ...


class Messenger(Protocol):
    def send(self, chat_id: str, text: str, buttons: list[tuple[str, str]] | None = None) -> dict:
        """chat_id "manager" = чат менеджера. buttons = [(подпись, данные кнопки)] под сообщением."""
        ...
