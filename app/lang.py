"""Язык разговора: русский, английский, латышский. Чистые функции без сети.

Правило: отвечаем на языке последнего сообщения. Если клиент прямо попросил другой язык («можете по-латышски?»),
держим его, пока клиент сам не перейдёт на третий. Случаи: docs/stages_and_safety.md, tests/test_lang.py."""

import re
import unicodedata

NAMES = {"ru": "Russian", "en": "English", "lv": "Latvian"}
I = re.IGNORECASE
_NOT_WORDS = re.compile(r"\S+@\S+|https?://\S+|www\.\S+|\b[\w.-]+\.(?:com|lv|de|eu|io|ru|example)\b", I)
_WORD = re.compile(r"[^\W\d_]+")
_LV_ONLY = re.compile(r"[āēīģķļņ]", I)
_LT_ONLY = re.compile(r"[ąęėįų]", I)          # литовский похож на латышский, но это не он
# частые слова без диакритики: так пишут с телефона («cik maksa jusu pakalpojumi»)
_LV_WORDS = frozenset(re.findall(r"\w+", (
    "labdien sveiki labrit labvakar paldies ludzu mums jums vai cik maksa gribam velamies vajag vajadzigs uznemums "
    "uznemumam musu jusu latviski latviesu krieviski angliski varat atbildet kads kada kadi kadas kapec esam "
    "razojam razotne pardodam pardot vacija vacijai klienti klientus majas nav lidz menesi vairak interese interesejas "
    "pakalpojumi pakalpojumus piedavajat stradajat zvanu nezinu velak budzets")))
_EN_WORDS = frozenset(re.findall(r"\w+", (
    "hi hello hey thanks thank yes no ok okay please price prices pricing cost costs how what who when where why help the "
    "you your we our is are can and for more info sure great good morning evening afternoon not")))


def _bare(word: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", word.lower()) if not unicodedata.combining(c))


def _latvian(text: str) -> bool:
    if _LT_ONLY.search(text):
        return False
    words = hits = 0
    for sentence in re.split(r"[.!?\n]+", text):
        for i, w in enumerate(_WORD.findall(sentence)):
            words += 1
            # имя собственное внутри английской фразы («in Valmierā») языком не считаем
            hits += _bare(w) in _LV_WORDS or bool(_LV_ONLY.search(w)) and (i == 0 or w[0].islower())
    return hits >= 2 and hits / words >= 0.2 or 0 < words <= 3 and hits >= 1


def detect(text: str, default: str = "ru") -> str:
    clean = _NOT_WORDS.sub(" ", text or "")
    letters = [c for c in clean if c.isalpha()]
    if _latvian(clean):
        return "lv"
    if len(letters) < 6:  # почта, код, «ok»: язык не понять, берём язык разговора
        return default
    cyr = sum("а" <= c.lower() <= "я" or c.lower() == "ё" for c in letters)
    if cyr / len(letters) >= 0.3:
        return "ru"
    words = [w.lower() for w in _WORD.findall(clean)]
    if len(words) <= 2 and not _EN_WORDS & set(words):  # «LinkedIn», «Litana Group»: название, а не язык
        return default
    return "en"


# ---------------------------------------------------------------- «можете ответить по-латышски?»

_TO = {"latv": "lv", "латы": "lv", "латв": "lv", "russ": "ru", "русс": "ru", "krie": "ru", "engl": "en", "англ": "en", "angl": "en", "angļ": "en"}
_RU_L = r"(латышск|латвийск|русск|английск)\w*"
_EN_L = r"(latvian|russian|english)\b"
_LV_L = r"(latviski|latviešu|latviesu|krieviski|krievu|angliski|angļu|anglu)\b"
_RU_V = r"(?:ответ(?:ь|ьте|ите|ить)|отвеча(?:й|йте|ете|ть|ешь)|пиш(?:и|ите|ете)|писать|напишите|говори(?:те|ть)|поговор\w+|общаться|общаемся|продолж\w+|перейд\w+|перейти)"
_EN_V = r"(?:answer|reply|respond|write|speak|talk|continue|switch|chat)"
_LV_V = r"(?:atbild\w*|rakst(?:iet|īt|it|i)\b|runāt\w*|runat\w*|runājat|turpin\w*)"
_ASK = [re.compile(p, I) for p in (
    rf"\b{_RU_V}\b[^.!?\n]{{0,40}}?\b(?:по|на)[\s-]+{_RU_L}",
    rf"\b(?:по|на)[\s-]+{_RU_L}[^.!?\n]{{0,25}}?\b{_RU_V}\b",
    rf"\b(?:можно|давайте|лучше)\s+(?:лучше\s+)?(?:по|на)[\s-]+{_RU_L}",
    rf"\b(?:can|could|would|will|do)\s+(?:you|we)\b[^.!?\n]{{0,25}}?\b{_EN_V}\b[^.!?\n]{{0,25}}?\b{_EN_L}",
    rf"\b(?:please|let'?s)\b[^.!?\n]{{0,20}}?\b{_EN_V}\b[^.!?\n]{{0,20}}?\b{_EN_L}",
    rf"\b(?:answer|reply|respond)\b[^.!?\n]{{0,20}}?\bin\s+{_EN_L}|\bin\s+{_EN_L}\W{{0,2}}please",
    rf"\b{_LV_V}[^.!?\n]{{0,30}}?\b{_LV_L}",
    rf"\b(?:var|varat|varam|lūdzu|ludzu)\s+{_LV_L}",
)]
# язык писем, сайта или покупателей — это про услугу, а не про наш разговор
_ABOUT_WORK = re.compile(r"письм|сайт|текст|кампан|рассыл|контент|реклам|лендинг|клиент|покупател|\bletter|e-?mail|campaign|website|content"
                         r"|\bcopy|\bads\b|outreach|client|customer|buyer|vēstul|mājaslap|\btekst|reklām|klient|kampaņ|\bsatur", I)
_NO = re.compile(rf"\bне\s+(?:надо\s+|нужно\s+)?{_RU_V}|\bdon'?t\b|\bnot in\b|\bne(?:atbild|rakst|runā)", I)


def requested(text: str) -> str | None:
    """Язык, на который клиент прямо просит перейти. Названо несколько — берём первый."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        if _ABOUT_WORK.search(sentence) or _NO.search(sentence):
            continue
        found = [m for rx in _ASK if (m := rx.search(sentence))]
        if found:
            m = min(found, key=lambda x: x.start(x.lastindex))
            return _TO[m.group(m.lastindex).lower()[:4]]
    return None


def of(texts: list[str], default: str = "ru") -> str:
    """Язык ответа по сообщениям клиента, от старых к новым."""
    lang, held = None, None          # held: на каком языке клиент писал, когда попросил другой
    for t in texts:
        got = detect(t, default="?")
        if ask := requested(t):
            lang, held = ask, got
        elif got not in ("?", held):
            lang, held = got, None
    if lang:
        return lang
    latin = any(sum(c.isascii() and c.isalpha() for c in _NOT_WORDS.sub(" ", t or "")) >= 6 for t in texts)
    return "en" if latin else default
