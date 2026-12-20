"""Telegram-канал: опрос Bot API (getUpdates), без публичного вебхука.

Опрос выбран вместо вебхука: на стенде не нужен открытый адрес для Telegram, бот работает за Caddy и VPN так же,
как локально. Каждый чат обрабатывается по очереди (порядок сообщений), разные чаты параллельно.

  /start <токен>  -> склейка с лидом из веба (токен одноразовый, 15 минут) и агент сам продолжает разговор
  /start          -> приветствие нового лида
  текст           -> обычный ход агента в общей ленте лида
"""

import html
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from app import agent, guards, identity
from app.db import session
from app.settings import get_settings
from app.trace import span

log = logging.getLogger("telegram")
API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 4000


class Bot:
    def __init__(self, token: str, client: httpx.Client | None = None) -> None:
        self.token = token
        self.http = client or httpx.Client(timeout=40)

    def call(self, method: str, **params) -> dict:
        r = self.http.post(API.format(token=self.token, method=method), json=params)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"telegram {method}: {data.get('description')}")
        return data["result"]

    def send(self, chat_id: int | str, text: str) -> None:
        for part in split(text):
            self.call("sendMessage", chat_id=chat_id, text=to_html(part), parse_mode="HTML",
                      link_preview_options={"is_disabled": True})


class TelegramMessenger:
    """Сообщения менеджеру в его личный чат с ботом. Кнопки = inline-клавиатура, нажатие приходит callback_query."""

    def __init__(self, st) -> None:
        self.bot, self.manager = Bot(st.telegram_bot_token), st.manager_chat_id

    def send(self, chat_id: str, text: str, buttons: list[tuple[str, str]] | None = None) -> dict:
        to = self.manager if chat_id == "manager" else chat_id
        parts = split(text)
        for i, part in enumerate(parts):
            extra = {}
            if buttons and i == len(parts) - 1:
                extra["reply_markup"] = {"inline_keyboard": [[{"text": b, "callback_data": d} for b, d in buttons]]}
            self.bot.call("sendMessage", chat_id=to, text=to_html(part), parse_mode="HTML",
                          link_preview_options={"is_disabled": True}, **extra)
        return {"ok": True}


def handle_callback(bot: Bot, cq: dict) -> None:
    """Кнопки под сообщением менеджеру. Нажать может только менеджер (случай 11 в docs/proposals.md)."""
    from app import proposals
    st = get_settings()
    uid, data = str((cq.get("from") or {}).get("id", "")), cq.get("data") or ""
    chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
    if not st.manager_chat_id or uid != st.manager_chat_id:
        with span("guard", "telegram_button_denied", channel="telegram", user=uid) as g:
            g.status = "blocked"
        bot.call("answerCallbackQuery", callback_query_id=cq["id"], text="Только для менеджера")
        return
    m = re.fullmatch(r"prop:(send|edit):(\d+)", data)
    if not m:
        bot.call("answerCallbackQuery", callback_query_id=cq["id"])
        return
    action, pid = m.group(1), int(m.group(2))
    if action == "edit":
        bot.call("answerCallbackQuery", callback_query_id=cq["id"])
        bot.send(chat_id, f"Текст предложения #{pid} правится в панели: "
                          f"{st.public_base_url.rstrip('/')}/console#leads . После правки нажмите там «Отправить».")
        return
    try:
        out = proposals.send(pid, by="telegram")
        msg = ("Уже было отправлено." if out.get("already") else
               "Отправлено лиду на почту ✓" if out["ok"] else "Не ушло: " + (out.get("error") or ""))
    except proposals.ProposalDenied as e:
        msg = f"Не отправлено: {e}"
    bot.call("answerCallbackQuery", callback_query_id=cq["id"], text=msg[:190])
    bot.send(chat_id, f"Предложение #{pid}: {msg}")


def to_html(text: str) -> str:
    """Ответ агента (простая разметка) -> HTML Telegram. Сначала экранируем, потом **жирный**."""
    t = html.escape(text, quote=False)
    t = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", t)
    return re.sub(r"^(Источник|Source):\s*", r"\1: ", t, flags=re.MULTILINE)


def split(text: str, limit: int = MAX_LEN) -> list[str]:
    parts, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) + 1 > limit and cur:
            parts.append(cur)
            cur = ""
        cur = (cur + "\n" + para) if cur else para
        while len(cur) > limit:
            parts.append(cur[:limit])
            cur = cur[limit:]
    return parts + ([cur] if cur else [])


def handle_update(bot: Bot, upd: dict, llm=None) -> None:
    if upd.get("callback_query"):
        handle_callback(bot, upd["callback_query"])
        return
    msg = upd.get("message") or {}
    chat, user = msg.get("chat") or {}, msg.get("from") or {}
    if chat.get("type") != "private" or not user or user.get("is_bot"):
        return  # группы и боты не обслуживаем
    uid, text = str(user["id"]), msg.get("text")
    lang = "en" if (user.get("language_code") or "").startswith("en") else "ru"
    if text is None:
        bot.send(chat["id"], guards.template("text_only", lang))
        return
    bot.call("sendChatAction", chat_id=chat["id"], action="typing")

    if text.startswith("/start"):
        token = text.split(maxsplit=1)[1].strip() if " " in text.strip() else ""
        if not token:
            with session() as db:
                known = identity.find_lead(db, "telegram", uid)
            if not known:
                with session() as db:
                    lid = identity.resolve_lead(db, "telegram", uid).id
                    identity.add_message(db, lid, "telegram", "out", guards.template("tg_start", lang),
                                         meta={"route": "template:tg_start"})
            bot.send(chat["id"], guards.template("tg_start", lang))
            return
        try:
            with session() as db:
                identity.redeem_handoff(db, token, "telegram", uid)
        except identity.IdentityError as e:
            log.info("handoff rejected for %s: %s", uid, e.reason)
            bot.send(chat["id"], guards.template("handoff_bad", lang))
            return
        r = agent.resume("telegram", uid, llm=llm)
        bot.send(chat["id"], r.text)
        return

    r = agent.handle("telegram", uid, text, llm=llm)
    bot.send(chat["id"], r.text)


def run() -> None:
    st = get_settings()
    if not st.telegram_bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set")
    bot = Bot(st.telegram_bot_token)
    bot.call("deleteWebhook", drop_pending_updates=False)
    log.info("polling as @%s", bot.call("getMe")["username"])
    locks: dict[int, threading.Lock] = {}
    pool = ThreadPoolExecutor(max_workers=4)

    def work(upd: dict) -> None:
        chat_id = ((upd.get("message") or (upd.get("callback_query") or {}).get("message") or {})
                   .get("chat") or {}).get("id", 0)
        with locks.setdefault(chat_id, threading.Lock()):  # один чат = строго по очереди
            try:
                with span("channel", "telegram_update", channel="telegram", update_id=upd.get("update_id")):
                    handle_update(bot, upd)
            except Exception:
                log.exception("update %s failed", upd.get("update_id"))
                try:
                    bot.send(chat_id, guards.template("error", "ru"))
                except Exception:
                    log.exception("could not report error to chat %s", chat_id)

    offset = None
    while True:
        try:
            updates = bot.call("getUpdates", timeout=30, offset=offset, allowed_updates=["message", "callback_query"])
        except Exception:
            log.exception("getUpdates failed, retrying in 5 s")
            time.sleep(5)
            continue
        for upd in updates:
            offset = upd["update_id"] + 1
            pool.submit(work, upd)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore"):  # httpx пишет полный адрес запроса, а в нём токен бота
        logging.getLogger(noisy).setLevel(logging.WARNING)
    run()
