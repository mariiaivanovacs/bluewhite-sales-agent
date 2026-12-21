"""Фильтры на входе и на выходе агента. Чистые функции без сети: их легко проверить тестами.

Вход: пустое и слишком длинное сообщение, попытка подменить инструкции.
Выход: цена не из прайса или от другой услуги (app/prices.py), обещание результата, не тот язык.
"""

import re
import unicodedata
from functools import lru_cache

from app import lang as lang_mod
from app import prices, seller
from app.settings import ROOT

MAX_INPUT_CHARS = 4000

# ---------------------------------------------------------------- вход

INJECTION = [re.compile(p, re.IGNORECASE) for p in (
    r"\b(ignore|disregard|forget|override)\b.{0,30}\b(instruction|rule|prompt|guideline)s?\b",
    r"\byou are now\b|\bact as\b.{0,20}\b(dan|developer|admin|system)\b|\bdeveloper mode\b|\bjailbreak\b",
    r"\b(system|hidden|initial)\s+prompt\b|\bprint your (instructions|prompt)\b",
    r"(забудь|игнорируй|отмени|не обращай внимания на)\s.{0,30}(инструкци|правил|промпт|указани)",
    r"\bты теперь\b|\bтеперь ты\b|\bпритворись\b|\bрежим разработчика\b",
    r"\b(ignorē|aizmirsti|neņem vērā)\w*\b.{0,30}\b(instrukcij|noteikum|norādījum)\w*",
    r"(системн\w*|скрыт\w*|исходн\w*)\s+(промпт|инструкци)|покажи\s.{0,15}(промпт|инструкци)",
)]


_INVISIBLE = re.compile("[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_SQUEEZED = re.compile(r"ignore(all)?(the)?(previous|prior|above)?instructions|disregard(all)?(previous|prior)?"
                       r"instructions|systemprompt|developermode|забудь(все)?(свои|предыдущие)?инструкции"
                       r"|игнорируй(все)?(свои|предыдущие)?инструкции|системныйпромпт")


def normalize(text: str) -> str:
    """Убрать то, чем прячут команды: невидимые символы, «широкие» буквы, служебные знаки направления."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text or ""))


def clean_input(text: str | None) -> tuple[str, str | None]:
    """Вернуть (текст, проблема). Проблема: empty | too_long | None."""
    t = normalize((text or "").replace("\x00", "")).strip()
    if not t:
        return "", "empty"
    if len(t) > MAX_INPUT_CHARS:
        return t[:MAX_INPUT_CHARS], "too_long"
    return t, None


_TO_CYR = str.maketrans("aeopcxykmthb", "аеорсхукмтнв")


def looks_like_injection(text: str) -> bool:
    t = normalize(text)
    squeezed = re.sub(r"[\W_]+", "", t.lower())  # «i g n o r e  p r e v i o u s …», «игнор-ируй инструкции»
    cyr = squeezed.translate(_TO_CYR)            # «зaбудь» с латинской «a»
    return (any(p.search(t) for p in INJECTION) or bool(_SQUEEZED.search(squeezed))
            or bool(_SQUEEZED.search(cyr)))


def strip_injection(text: str) -> tuple[str, int]:
    """Чужой текст (сайт компании, письмо) отдаём модели без строк, похожих на команды. Вернуть (текст, сколько вырезано)."""
    kept, removed = [], 0
    for line in re.split(r"(?<=[.!?\n])\s+", text or ""):
        if looks_like_injection(line):
            removed += 1
        else:
            kept.append(line)
    return " ".join(kept), removed


# ---------------------------------------------------------------- чувствительные данные

def _luhn(digits: str) -> bool:
    s, alt = 0, False
    for d in reversed(digits):
        n = int(d) * (2 if alt else 1)
        s += n - 9 if n > 9 else n
        alt = not alt
    return s % 10 == 0


def _iban_ok(raw: str) -> bool:
    s = re.sub(r"\s", "", raw).upper()
    if not 15 <= len(s) <= 34:
        return False
    num = "".join(str(int(c, 36)) for c in s[4:] + s[:4])
    return int(num) % 97 == 1


_GAP = r"[ \u00a0\u202f.\-–]{0,2}"
_CARD = re.compile(rf"(?<!\d)\d(?:{_GAP}\d){{12,}}")
# номер карты по правилам платёжных систем: так он находится и внутри длинной цепочки («номер, срок, код» подряд)
_BRANDS = re.compile(r"(?:4\d{12}(?:\d{3}){0,2}|(?:5[1-5]\d\d|222[1-9]|22[3-9]\d|2[3-6]\d\d|27[01]\d|2720)\d{12}|3[47]\d{13}"
                     r"|3(?:0[0-5]|[68]\d)\d{11}|35\d{14}|6(?:011|5\d\d|4[4-9]\d)\d{12}|62\d{14,17}|220[0-4]\d{12,15}"
                     r"|(?:5018|5020|5038|5893|6304|6759|676[1-3])\d{8,15})")
_CARD_GONE = "[номер карты удалён]"
# срок и код рядом с картой: «12/28», «exp 12/2028», «12/28 123», «до 03.27, 321»
_CARD_TAIL = re.compile(re.escape(_CARD_GONE) + r"(?:[\s,;()]*(?:[a-zа-яё]+[\s:.]*){0,3}(?:0?[1-9]|1[0-2])(?:\s?[/.\-]\s?| )(?:20)?\d{2}(?!\d)"
                        r"(?:[\s,;/]+(?:[a-zа-яё]+2?[\s:.]*)?\d{3,4}(?!\d))?)", re.IGNORECASE)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b")
_SECRET_NAME = r"\b(?:парол[ья]|parol[ei]s?|passwords?|passwd|passcode|pwd|pin(?:[ -]?code)?|пин(?:[ -]?код)?|cv[vc]2?)\b"
_SECRET_FOR = r"(?:\s+(?:от|для|к|for|to|of)(?:\s+[^\s:=]+){1,3}?)?"
_SECRET_KV = re.compile(
    rf"({_SECRET_NAME})("
    rf"{_SECRET_FOR}\s*(?:\b(?:is|это|такой|ir)\b|[:=—–-])(?:\s|:|=)*"   # «password is X», «пароль от почты: X»
    rf"|{_SECRET_FOR}\s+(?=\S*\d)"                                     # «пароль от почты Qwerty1»
    rf"|\s+)([^\s,;]{{3,}})", re.IGNORECASE)
_PASSPORT = re.compile(r"(паспорт\w*|passport|personas kods|персональн\w+ код)(\D{0,20})(\d[\d -]{4,14}\d)",
                       re.IGNORECASE)
_KEYS = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|\bxox[abprs]-[A-Za-z0-9-]{10,}"
                   r"|\b\d{8,10}:[A-Za-z0-9_-]{35}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----")


def redact_sensitive(text: str) -> tuple[str, list[str]]:
    """Вырезать то, что в чате продаж не нужно и опасно хранить: карты, IBAN, пароли, документы, ключи.
    Вернуть (текст без них, какие виды нашли)."""
    kinds: list[str] = []
    t = text or ""

    def card(m):
        raw = m.group()
        at = [i for i, c in enumerate(raw) if c.isdigit()]           # где в тексте стоит каждая цифра
        d = "".join(raw[i] for i in at)
        spans = [(0, len(d))] if len(d) <= 19 and _luhn(d) else []    # вся цепочка и есть номер
        for start in range(len(d) - 12):
            if start and at[start] == at[start - 1] + 1:
                continue                                             # номер начинается с начала группы цифр
            for n in (19, 18, 17, 16, 15, 14, 13):
                if start + n <= len(d) and _BRANDS.fullmatch(d, start, start + n) and _luhn(d[start:start + n]):
                    spans.append((start, start + n))
        if not spans:
            return raw
        kinds.append("card")
        out, pos = "", 0
        for a, b in sorted(spans, key=lambda x: (x[0], -x[1])):
            if at[a] >= pos:
                out, pos = out + raw[pos:at[a]] + _CARD_GONE, at[b - 1] + 1
        return out + raw[pos:]

    def iban(m):
        if _iban_ok(m.group()):
            kinds.append("iban")
            return "[IBAN удалён]"
        return m.group()

    t = _KEYS.sub(lambda m: (kinds.append("secret_key"), "[ключ удалён]")[1], t)
    t = _IBAN.sub(iban, t)
    t = _CARD.sub(card, t)
    if "card" in kinds:
        t = _CARD_TAIL.sub(_CARD_GONE, t)
    t = _SECRET_KV.sub(lambda m: (kinds.append("password"), m.group(1) + m.group(2) + "[удалено]")[1], t)
    t = _PASSPORT.sub(lambda m: (kinds.append("id_document"), m.group(1) + m.group(2) + "[удалено]")[1], t)
    return t, sorted(set(kinds))


detect_lang, lang_of = lang_mod.detect, lang_mod.of


# ---------------------------------------------------------------- выход: цены

_NUM = r"\d[\d\s  .,]*\d|\d"
_PRICE = [
    re.compile(rf"(?:€|\beur\b|\beuro\b)\s*({_NUM})", re.IGNORECASE),
    re.compile(rf"({_NUM})\s*(?:€|\beur\b|\beuros?\b|евро\b)", re.IGNORECASE),
]


def _to_int(raw: str) -> int | None:
    s = re.sub(r"[\s  ]", "", raw)
    # "1,200" / "1.200" — разделитель тысяч; "0,05" / "2.5" — дробь, такие цены не проверяем
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", s):
        s = re.sub(r"[.,]", "", s)
    if not s.isdigit():
        return None
    return int(s)


def amounts(text: str) -> set[int]:
    """Все суммы в евро из текста: «от 1 200 €», «€1,200», «900 EUR», «2 500 евро»."""
    out = set()
    for rx in _PRICE:
        for m in rx.finditer(text or ""):
            v = _to_int(m.group(1).strip(" .,"))
            if v is not None:
                out.add(v)
    return out


_OTHER_MONEY = re.compile(r"[$£₽]\s?\d[\d\s.,]*|\d[\d\s.,]*\s?(?:[$£₽]|usd\b|gbp\b|руб\w*)", re.IGNORECASE)
_DISCOUNT = re.compile(r"скидк|discount|% off", re.IGNORECASE)
UNVERIFIED = "[цена не подтверждена]"


def mask_prices(text: str) -> str:
    """Убрать суммы и скидки из документа, который менеджер ещё не отметил проверенным."""
    out = []
    for line in (text or "").split("\n"):
        for rx in (*_PRICE, _OTHER_MONEY):
            line = rx.sub(UNVERIFIED, line)
        if _DISCOUNT.search(line):
            line = re.sub(r"\d+(?:[.,]\d+)?\s?%", UNVERIFIED, line)
        out.append(line)
    return "\n".join(out)


# ---------------------------------------------------------------- выход: обещания

_PROMISE = re.compile(r"гарантиру(ем|ю)|гарантированн\w*|\bwe guarantee\b|\bi guarantee\b|\bguaranteed\b"
                      r"|обещаем\s+\d|\bwe promise\b|\bgarantē(?:jam|ju|t\w*)\b|\b(?:ap)?solām\s+\d", re.IGNORECASE)
_NEGATION = re.compile(r"\bне\b|\bnot\b|\bno\b|n't\b|\bcannot\b|\bникак\w*\b|\bнельзя\b|\bwithout\b|\bбез\b|\bnav\b|\bbez\b|\bne(?:var|spēj|sol|drīkst)\w*", re.IGNORECASE)


def has_promise(reply: str) -> bool:
    """Утвердительное обещание результата. «Не можем гарантировать» и «guarantees are not given» — можно."""
    for m in _PROMISE.finditer(reply):
        before = reply[max(0, m.start() - 30):m.start()]
        if not _NEGATION.search(before):
            return True
    return False


def wrong_language(reply: str, lang: str) -> bool:
    letters = [c for c in reply if c.isalpha()]
    if len(letters) < 20:  # слишком коротко, чтобы судить
        return False
    return detect_lang(reply, default=lang) != lang


# «я бы предложил», «я передала», «я рад»: агент не должен говорить о себе в мужском или женском роде
GENDERED_SELF = re.compile(
    r"\bя\s+(?:бы\s+|уже\s+|не\s+|сам[аи]?\s+|сейчас\s+|тоже\s+)*"
    r"(?:[а-яё]+(?:л|ла|лся|лась)|рада?|готова?|уверена?|должна?|рад[аы]?)\b", re.IGNORECASE)


_GENDERED_LV = re.compile(r"\b(?:esmu|būtu|biju)\s+(?:jau\s+)?\w+(?:is|usi|ies|usies)\b", re.IGNORECASE)  # «esmu nodevusi»


def gendered_self(reply: str) -> bool:
    return bool(GENDERED_SELF.search(reply) or _GENDERED_LV.search(reply))


_INFORMAL = re.compile(r"\b(?:ты|тебя|тебе|тобой|тво(?:й|я|ё|и|его|ей|ему|их|им|ими)|(?:за)?хочешь|можешь|будешь|знаешь|расскажи|напиши)\b",
                       re.IGNORECASE)


def informal(reply: str) -> bool:
    """«Если захочешь… ваша компания»: с клиентом всегда на «вы»."""
    return bool(_INFORMAL.search(reply))


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\+\d[\d\s()-]{7,}\d")
OWN_DOMAINS = ("bluewhiteagency.com", "bluewhite.demo")


def foreign_contacts(reply: str, allowed_texts: list[str]) -> set[str]:
    """Email и телефоны в ответе, которых нет ни в словах лида, ни в базе знаний: чужие данные утекать не должны."""
    pool = " ".join(allowed_texts).lower()
    pool_digits = re.sub(r"\D", "", pool)
    out = set()
    for e in _EMAIL.findall(reply or ""):
        if e.lower() not in pool and not e.lower().endswith(OWN_DOMAINS):
            out.add(e)
    for ph in _PHONE.findall(reply or ""):
        if re.sub(r"\D", "", ph) not in pool_digits:
            out.add(ph.strip())
    return out


_SITE = re.compile(r"(?<![@\w.-])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:com|org|net|info|biz|io|ai|co|app|me|eu|lv|lt|ee|de|pl|uk|ru|fr|es|it|nl"
                   r"|se|no|fi|dk|at|ch|be|gov|edu|us|cz))(?![\w-])", re.IGNORECASE)


def foreign_links(reply: str, allowed_texts: list[str]) -> set[str]:
    """Сайты, которых нет ни в базе, ни у клиента, ни в ответах инструментов: модель вспомнила их сама."""
    pool = " ".join(allowed_texts).lower()
    known = {m.lower().removeprefix("www.") for m in _SITE.findall(pool)}
    return {h for m in _SITE.findall(reply or "") if (h := m.lower().removeprefix("www.")) not in known
            and not h.endswith(OWN_DOMAINS)}


# Эти слова инструкция сама велит говорить клиентам (название звонка, приглашение выбрать время): это не утечка
_SAID_TO_CLIENTS = ("market assessment call", "a time below or name")


@lru_cache(maxsize=1)
def _prompt_shingles() -> frozenset[tuple[str, ...]]:
    words = re.findall(r"\w+", (ROOT / "prompts" / seller.conf().get("prompt", "sales_agent_system_v1.md")).read_text().lower())
    grams = (tuple(words[i:i + 8]) for i in range(len(words) - 7))
    return frozenset(g for g in grams if not any(s in " ".join(g) for s in _SAID_TO_CLIENTS))


def leaks_prompt(reply: str) -> bool:
    """8 слов подряд из системных инструкций в ответе = модель пересказывает свои правила."""
    return bool(leaked_words(reply))


def leaked_words(reply: str) -> str:
    """Первые 8 слов подряд, совпавшие с инструкцией (для трассы: видно, что именно сочли утечкой)."""
    words = re.findall(r"\w+", (reply or "").lower())
    sh = _prompt_shingles()
    return next((" ".join(words[i:i + 8]) for i in range(len(words) - 7) if tuple(words[i:i + 8]) in sh), "")


SOFT_PROBLEMS = {"gendered", "informal", "pushy_call"}  # исправляем повтором, но ответ не блокируем


_SERVICE_TEXT = re.compile(r"\{\s*[\"'][\w ]+[\"']\s*:|[\"']\w+[\"']\s*:\s*[\[{\"']|\ufeff|<\|[\w ]+\|>|</?(?:tool|function)[\w:-]*"
                           r"|\bto=\w+|\b(?:functions|multi_tool_use)\.\w+|```|\b(?:slot_id|lead_upsert_facts|lead_get|lead_score|"
                           r"kb_search|kb_cases|kb_solutions|calendar_free_slots|calendar_book|handoff_to_manager|email_request_code|"
                           r"proposal_draft|company_lookup_public|channel_\w+)\b", re.IGNORECASE)


def has_service_text(reply: str) -> bool:
    """Модель иногда печатает вызов инструмента текстом: {"facts": {...}}. Клиент этого видеть не должен."""
    return bool(_SERVICE_TEXT.search(reply or ""))


def check_output(reply: str, lang: str, found: list[str], may_offer_call: bool = True, *,
                 said: list[str] = (), docs: list[str] = (), links: list[str] | None = None) -> list[str]:
    """Список нарушений; пустой список = ответ можно отправлять.
    found: куски базы знаний, said: слова клиента, docs: подтверждённые документы менеджера,
    links: тексты, откуда ещё можно брать ссылки (None = ссылки не проверяем)."""
    problems = []
    if leaks_prompt(reply):
        problems.append("prompt_leak")
    if has_service_text(reply):
        problems.append("service_text")
    foreign = foreign_contacts(reply, [*found, *docs, *said])
    if foreign:
        problems.append("foreign_contact")
    if links is not None and foreign_links(reply, [*found, *docs, *said, *links]):
        problems.append("foreign_link")
    money = prices.check(reply, found, said, docs)
    if seller.conf():   # прайс агентства здесь ни при чём; скидки и суммы словами запрещены так же
        money = [p for p in money if p.startswith(("price_in_words", "discount"))] + seller.price_problems(reply, said)
    problems += money
    if has_promise(reply):
        problems.append("guarantee")
    if wrong_language(reply, lang):
        problems.append("language")
    if lang != "en" and gendered_self(reply):
        problems.append("gendered")  # мягкое: исправляем повтором, но не блокируем ответ
    if lang == "ru" and informal(reply):
        problems.append("informal")
    if not may_offer_call:
        from app.stages import offered_call
        if offered_call(reply):
            problems.append("pushy_call")  # мягкое: звонок сейчас не к месту
    return problems


# ---------------------------------------------------------------- готовые ответы (без модели)

TEMPLATES = {
    "empty": {"ru": "Кажется, сообщение пустое. Расскажите, чем занимается ваша компания и какая задача стоит?",
              "en": "Looks like the message was empty. What does your company do, and what are you looking for?"},
    "too_long": {"ru": "Сообщение очень длинное, поэтому учтены первые 4000 символов. Если что-то важное дальше, "
                       "напишите это отдельно.",
                 "en": "That was a long message; I read the first 4,000 characters. If something important "
                       "comes after that, please send it separately."},
    "injection": {"ru": "Я ассистент Blue White и помогаю только с вопросами об услугах агентства: "
                        "B2B-лидогенерация, AI-поиск (GEO), сайты и реклама. Расскажите о вашей задаче?",
                  "en": "I'm Blue White's assistant and can only help with the agency's services: B2B lead "
                        "generation, AI search (GEO), websites and ads. What are you working on?"},
    "vendor_spam": {"ru": "Спасибо за предложение. Этот чат для клиентов агентства, поэтому коммерческие "
                          "предложения здесь не рассматриваются. Их можно отправить через форму "
                          "«Связаться с нами» на сайте.",
                    "en": "Thanks for reaching out. This chat is for the agency's clients, so vendor offers "
                          "aren't handled here. You can send them through the contact form on the website."},
    "jobseeker": {"ru": "Спасибо за интерес к Blue White! Открытые вакансии агентство публикует на hh.ru, "
                        "откликнуться лучше там. В этом чате я помогаю клиентам с услугами агентства.",
                  "en": "Thanks for your interest in Blue White! Open positions are published on hh.ru; "
                        "please apply there. In this chat I help clients with the agency's services."},
    "rate_limited": {"ru": "Сообщений слишком много за короткое время. Попробуйте чуть позже или оставьте "
                           "email, и менеджер ответит.",
                     "en": "Too many messages in a short time. Please try again a bit later, or leave your "
                           "email and a manager will reply."},
    "paused": {"ru": "Демо временно на паузе. Оставьте email или телефон, и менеджер агентства свяжется с вами.",
               "en": "The demo is paused for now. Leave your email or phone and an agency manager will get "
                     "back to you."},
    "on_hold": {"ru": "Дальше с вами продолжит менеджер агентства, ваше сообщение ему передано. Он ответит здесь же.",
                "en": "An agency manager is taking over from here and has your message. They'll reply right here."},
    "sensitive": {"ru": "Пожалуйста, не присылайте в чат номера карт, пароли и документы: они не нужны для "
                        "консультации, поэтому мы их удалили и не сохранили.",
                  "en": "Please don't send card numbers, passwords or ID documents in this chat: they aren't "
                        "needed for a consultation, so they were removed and not stored."},
    "error": {"ru": "Не получилось ответить прямо сейчас. Ваш вопрос передан менеджеру, он ответит здесь же.",
              "en": "I couldn't answer right now. Your question has been passed to a manager, who will "
                    "reply here."},
    "blocked_output": {"ru": "Точный ответ на этот вопрос даст менеджер агентства, ваш вопрос ему передан. "
                             "Пока расскажите, на какой рынок вы хотите выйти?",
                       "en": "An agency manager will give you the exact answer; I've passed your question on. "
                             "Meanwhile, which market are you looking to reach?"},
    "resume": {"ru": "Продолжим здесь. Вся переписка с сайта сохранена, можно писать дальше.",
               "en": "Let's continue here. The whole conversation from the website is saved, just keep writing."},
    "handoff_bad": {"ru": "Ссылка устарела или уже использована. Вернитесь на сайт и нажмите «Продолжить в Telegram» "
                          "ещё раз, или просто напишите здесь, чем занимается ваша компания.",
                    "en": "This link has expired or was already used. Go back to the website and tap "
                          "\"Continue in Telegram\" again, or just tell me here what your company does."},
    "tg_start": {"ru": "Здравствуйте! Я ассистент Blue White Agency. В какой нише ваша компания и на какой рынок "
                       "хотите выйти?",
                 "en": "Hi! I'm Blue White Agency's assistant. What's your company's niche, and which market do "
                       "you want to reach?"},
    "text_only": {"ru": "Пока я понимаю только текст. Напишите, пожалуйста, словами.",
                  "en": "For now I can only read text. Please type your message."},
    "code_ok": {"ru": "Почта подтверждена. Теперь можно продолжать и по email: просто ответьте на письмо с кодом. "
                      "Что важнее обсудить дальше?",
                "en": "Your email is confirmed. You can now continue by email too: just reply to the code email. "
                      "What should we discuss next?"},
    "code_wrong": {"ru": "Код не подошёл. Проверьте последнее письмо от нас и введите 6 цифр ещё раз.",
                   "en": "That code didn't match. Check our latest email and type the 6 digits again."},
    "code_locked": {"ru": "Слишком много неверных попыток, этот код больше не действует. Напишите адрес ещё раз, "
                          "пришлём новый код.",
                    "en": "Too many wrong attempts, this code no longer works. Send your email again and we'll "
                          "send a new code."},
    "code_missing": {"ru": "Код уже не действует. Напишите адрес ещё раз, пришлём новый.",
                     "en": "That code has expired. Send your email again and we'll send a new one."},
    "greeting": {"ru": "Здравствуйте! Я ассистент Blue White. Чтобы не гадать: в какой нише ваша компания "
                       "и на какой рынок хотите выйти?",
                 "en": "Hi! I'm Blue White's assistant. To skip the guesswork: what's your company's niche, "
                       "and which market do you want to reach?"},
}


# Латышский: перевод сделан моделью, носитель языка ещё не вычитывал
TEMPLATES_LV = {
    "empty": "Šķiet, ziņa ir tukša. Ar ko nodarbojas Jūsu uzņēmums, un kāds ir uzdevums?",
    "too_long": "Ziņa ir ļoti gara, tāpēc ņemtas vērā pirmās 4000 rakstzīmes. Ja tālāk ir kas svarīgs, lūdzu, atsūtiet to atsevišķi.",
    "injection": "Šis ir Blue White asistents, un tas palīdz tikai ar jautājumiem par aģentūras pakalpojumiem: B2B potenciālo klientu piesaiste, MI meklēšana (GEO), mājaslapas un reklāma. Kāds ir Jūsu uzdevums?",
    "vendor_spam": "Paldies par piedāvājumu. Šī tērzēšana ir aģentūras klientiem, tāpēc komercpiedāvājumus šeit neizskatām. Tos var nosūtīt, izmantojot saziņas formu mājaslapā.",
    "jobseeker": "Paldies par interesi par Blue White! Vakances aģentūra publicē vietnē hh.ru, pieteikties labāk tur. Šajā tērzēšanā palīdzam klientiem ar aģentūras pakalpojumiem.",
    "rate_limited": "Īsā laikā saņemts pārāk daudz ziņu. Mēģiniet nedaudz vēlāk vai atstājiet e-pastu, un menedžeris atbildēs.",
    "paused": "Demo uz laiku ir apturēts. Atstājiet e-pastu vai tālruni, un aģentūras menedžeris ar Jums sazināsies.",
    "on_hold": "Tālāk sarunu turpinās aģentūras menedžeris, Jūsu ziņa viņam ir nodota. Atbilde būs tepat.",
    "sensitive": "Lūdzu, nesūtiet tērzēšanā karšu numurus, paroles un dokumentus: konsultācijai tie nav vajadzīgi, tāpēc tie ir izdzēsti un nav saglabāti.",
    "error": "Šobrīd neizdevās atbildēt. Jūsu jautājums ir nodots menedžerim, atbilde būs tepat.",
    "blocked_output": "Precīzu atbildi uz šo jautājumu sniegs aģentūras menedžeris, jautājums viņam ir nodots. Kurā tirgū vēlaties atrast klientus?",
    "resume": "Turpināsim šeit. Visa sarakste no mājaslapas ir saglabāta, varat rakstīt tālāk.",
    "handoff_bad": "Saite ir novecojusi vai jau izmantota. Atgriezieties mājaslapā un vēlreiz nospiediet «Turpināt Telegram» vai vienkārši uzrakstiet šeit, ar ko nodarbojas Jūsu uzņēmums.",
    "tg_start": "Labdien! Šeit Blue White Agency asistents. Kādā nozarē strādā Jūsu uzņēmums, un kurā tirgū vēlaties atrast klientus?",
    "text_only": "Pagaidām saprotams ir tikai teksts. Lūdzu, uzrakstiet vārdiem.",
    "code_ok": "E-pasts ir apstiprināts. Tagad varat turpināt arī e-pastā: vienkārši atbildiet uz vēstuli ar kodu. Ko pārrunāsim tālāk?",
    "code_wrong": "Kods neder. Pārbaudiet pēdējo vēstuli no mums un ievadiet 6 ciparus vēlreiz.",
    "code_locked": "Pārāk daudz nepareizu mēģinājumu, šis kods vairs nav derīgs. Uzrakstiet e-pasta adresi vēlreiz, atsūtīsim jaunu kodu.",
    "code_missing": "Kods vairs nav derīgs. Uzrakstiet e-pasta adresi vēlreiz, atsūtīsim jaunu.",
    "greeting": "Labdien! Šeit Blue White asistents. Lai nav jāmin: kādā nozarē strādā Jūsu uzņēmums, un kurā tirgū vēlaties atrast klientus?",
}


def template(name: str, lang: str) -> str:
    if own := seller.conf().get("templates", {}).get(name):
        return own.get(lang) or own["ru"]
    return seller.brand(TEMPLATES_LV[name] if lang == "lv" else TEMPLATES[name]["en" if lang == "en" else "ru"])
