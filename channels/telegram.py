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
        # карточки менеджеру идут через отдельного бота, если он есть: клиентский бот остаётся только для клиентов
        self.bot, self.manager = Bot(st.manager_bot_token or st.telegram_bot_token), st.manager_chat_id

    def send(self, chat_id: str, text: str, buttons: list[tuple[str, str]] | None = None) -> dict:
        to = self.manager if chat_id == "manager" else chat_id
        parts = split(text)
        for i, part in enumerate(parts):
            extra = {}
            if buttons and i == len(parts) - 1:
                extra["reply_markup"] = {"inline_keyboard": [[
                    {"text": b, "url": d[4:]} if d.startswith("url:") else {"text": b, "callback_data": d}
                    for b, d in buttons]]}
            self.bot.call("sendMessage", chat_id=to, text=to_html(part), parse_mode="HTML",
                          link_preview_options={"is_disabled": True}, **extra)
        return {"ok": True}


EDITING: dict[str, int] = {}   # менеджер -> предложение, которое он сейчас правит (после перезапуска помогает ответ на сообщение)
EDIT_MAX = 3500                # длиннее Telegram режет сообщение на части, и мы сохранили бы только кусок письма
EDIT_MIN = 40                  # «ок» или «привет» не должны заменить письмо целиком
_STATUS_RU = {"sent": "уже отправлено клиенту", "sending": "уже отправляется", "rejected": "отклонено раньше",
              "replaced": "заменено новой версией, решайте по последней карточке"}


def _denied_ru(e: Exception) -> str:
    """Причина отказа словами для менеджера."""
    s = str(e)
    if s.startswith("price does not match"):
        return f"у этой услуги в прайсе нет такой цены: {s.split(': ', 1)[1]}. Уберите её или поставьте цену из прайса"
    if "no confirmed email" in s:
        return "клиент ещё не подтвердил почту, агент просит её в чате"
    m = re.match(r"proposal is (\w+)", s)
    return _STATUS_RU.get(m.group(1), s) if m else "предложение уже решено или не найдено"


def _drop_buttons(bot: Bot, chat_id, message_id) -> None:
    if not message_id:
        return
    try:
        bot.call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup={"inline_keyboard": []})
    except Exception:
        log.exception("could not remove buttons")


def start_edit(bot: Bot, chat_id, uid: str, pid: int) -> bool:
    """«Поправить»: текст блоком, который копируется одним нажатием, и просьба прислать новый."""
    from app import proposals
    try:
        p = proposals.for_edit(pid)
    except proposals.ProposalDenied as e:
        bot.send(chat_id, f"Предложение #{pid}: {_denied_ru(e)}.")
        return False
    letter = f"Тема: {p['subject']}\n\n{p['body']}"
    if len(letter) > EDIT_MAX:
        bot.send(chat_id, f"Письмо #{pid} слишком длинное для правки в Telegram. Поправьте его в панели: "
                          f"{get_settings().public_base_url.rstrip('/')}/console#lead-{p['lead_id']}")
        return False
    EDITING[uid] = pid
    bot.call("sendMessage", chat_id=chat_id, text=f"<pre>{html.escape(letter, quote=False)}</pre>", parse_mode="HTML",
             link_preview_options={"is_disabled": True})
    bot.call("sendMessage", chat_id=chat_id,
             text=(f"Правка предложения #{pid}. Скопируйте текст выше, измените и пришлите мне письмо целиком. "
                   "Клиенту ничего не уйдёт, пока вы не нажмёте «Отправить». Передумали: /cancel"),
             reply_markup={"force_reply": True, "input_field_placeholder": "Новый текст письма"})
    return True


def manager_message(bot: Bot, msg: dict) -> None:
    """Сообщение менеджера: новый текст письма, отмена правки или просто приветствие."""
    from app import proposals
    chat_id, uid = msg["chat"]["id"], str(msg["from"]["id"])
    text = (msg.get("text") or "").strip()
    asked = re.match(r"Правка предложения #(\d+)", (msg.get("reply_to_message") or {}).get("text") or "")
    pid = int(asked.group(1)) if asked else EDITING.get(uid)
    if pid is None:
        bot.send(chat_id, MANAGER_HELLO)
        return
    if text.startswith("/"):                       # /cancel, /start: выйти из правки и вернуть карточку с кнопками
        EDITING.pop(uid, None)
        bot.send(chat_id, f"Правка #{pid} отменена, текст прежний.")
        try:
            proposals.for_edit(pid)
        except proposals.ProposalDenied:
            return
        proposals._notify_manager(pid)
        return
    if len(text) < EDIT_MIN:
        bot.send(chat_id, "Это не похоже на письмо целиком. Пришлите весь новый текст одним сообщением или нажмите /cancel.")
        return
    if len(text) > EDIT_MAX:
        bot.send(chat_id, f"Слишком длинно для одного сообщения (больше {EDIT_MAX} знаков), ничего не сохранено. "
                          "Сократите текст или поправьте в панели. Отменить: /cancel")
        return
    try:
        subject, body = proposals.for_edit(pid)["subject"], text
        head = re.match(r"(?:Тема|Subject):[ \t]*(.*)(?:\n|$)", text, re.IGNORECASE)
        if head:
            subject, body = head.group(1).strip() or subject, text[head.end():].strip()
        if len(body) < EDIT_MIN:
            bot.send(chat_id, "В сообщении есть тема, но почти нет текста письма. Пришлите письмо целиком или нажмите /cancel.")
            return
        proposals.save(pid, subject, body)
    except proposals.ProposalDenied as e:
        if str(e).startswith("price"):             # правка продолжается: менеджер пришлёт исправленный текст
            EDITING[uid] = pid
            bot.send(chat_id, f"Не сохранено: {_denied_ru(e)} и пришлите письмо ещё раз. Отменить: /cancel")
        else:
            EDITING.pop(uid, None)
            bot.send(chat_id, f"Не сохранено. Предложение #{pid}: {_denied_ru(e)}.")
        return
    EDITING.pop(uid, None)
    bot.send(chat_id, "Сохранено. Вот новая версия, проверьте и нажмите «Отправить».")
    proposals._notify_manager(pid)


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
    m = re.fullmatch(r"prop:(send|edit|reject):(\d+)", data)
    if not m:
        bot.call("answerCallbackQuery", callback_query_id=cq["id"])
        return
    action, pid = m.group(1), int(m.group(2))
    mid = (cq.get("message") or {}).get("message_id")
    if action == "edit":
        bot.call("answerCallbackQuery", callback_query_id=cq["id"])
        if start_edit(bot, chat_id, uid, pid):
            _drop_buttons(bot, chat_id, mid)       # старая карточка не должна отправлять, пока текст правят
        return
    EDITING.pop(uid, None)
    done = True
    try:
        if action == "reject":
            proposals.reject(pid, by="telegram")
            msg = "Не отправлено: клиенту ничего не ушло"
        else:
            out = proposals.send(pid, by="telegram")
            done = out["ok"]
            msg = ("Уже было отправлено раньше" if out.get("already") else
                   "Отправлено клиенту на почту ✓" if out["ok"] else
                   "Письмо не ушло, сбой почты. Нажмите «Отправить» ещё раз чуть позже")
    except proposals.ProposalDenied as e:
        done = "no confirmed email" not in str(e)  # почту ещё подтвердят: кнопки нужны
        msg = f"Не получилось: {_denied_ru(e)}"
    bot.call("answerCallbackQuery", callback_query_id=cq["id"], text=msg[:190])
    if done:                                       # убрать кнопки: решение принято
        _drop_buttons(bot, chat_id, mid)
    bot.send(chat_id, f"Предложение #{pid}: {msg}")


def to_html(text: str) -> str:
    """Ответ агента (простая разметка) -> HTML Telegram. Сначала экранируем, потом **жирный**."""
    t = html.escape(text, quote=False)
    t = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", t)
    return re.sub(r"^(Источник|Source|Avots):\s*", r"\1: ", t, flags=re.MULTILINE)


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
    lang = {"en": "en", "lv": "lv"}.get((user.get("language_code") or "")[:2], "ru")
    if text is None:
        bot.send(chat["id"], guards.template("text_only", lang))
        return
    bot.call("sendChatAction", chat_id=chat["id"], action="typing")

    st = get_settings()
    if st.manager_chat_id and uid == st.manager_chat_id and not st.manager_bot_token:  # без отдельного бота
        manager_message(bot, msg)
        return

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
    if r.text:  # пусто: разговор ведёт человек
        bot.send(chat["id"], r.text)


MANAGER_HELLO = ("Это рабочий бот менеджера Blue White. Сюда приходят предложения, которые агент подготовил "
                 "для клиентов: проверьте и нажмите «Отправить». Клиенты этого бота не видят.")


def handle_manager_update(bot: Bot, upd: dict) -> None:
    """Бот менеджера: только кнопки и приветствие. Чужим отвечает, что бот служебный."""
    st = get_settings()
    if upd.get("callback_query"):
        handle_callback(bot, upd["callback_query"])
        return
    msg = upd.get("message") or {}
    chat, user = msg.get("chat") or {}, msg.get("from") or {}
    if chat.get("type") != "private" or not user or user.get("is_bot"):
        return
    if str(user["id"]) == st.manager_chat_id:
        manager_message(bot, msg)
    else:
        log.info("manager bot: stranger %s", user["id"])
        bot.send(chat["id"], "Это служебный бот агентства. Написать нам можно на сайте bluewhiteagency.com.")


def run(manager: bool = False) -> None:
    st = get_settings()
    token = st.manager_bot_token if manager else st.telegram_bot_token
    if not token:
        raise SystemExit("MANAGER_BOT_TOKEN is not set" if manager else "TELEGRAM_BOT_TOKEN is not set")
    bot = Bot(token)
    handler = handle_manager_update if manager else handle_update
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
                    handler(bot, upd)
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
    import sys
    run(manager="--manager" in sys.argv)
