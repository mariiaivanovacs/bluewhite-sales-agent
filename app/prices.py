"""Цены в ответе агента: сверяем сумму вместе с услугой, к которой она относится (docs/price_filter.md).

Чистые функции без сети. Сумма проходит, если:
- это цена именно той услуги, о которой идёт речь (config/prices.yaml или документ, который подтвердил менеджер);
- это бюджет или другие цифры самого клиента, и они так и названы;
- агент её отклоняет или не подтверждает;
- это цифра из кейса на сайте, а не цена.
Число, которое назвал клиент, ценой агентства не становится."""

import re
from functools import lru_cache

import yaml

from app.settings import ROOT

I = re.IGNORECASE
_NUM = r"\d{1,3}(?:[ \u00a0\u202f\u2009.,]\d{3})+(?!\d)|\d+(?:[.,]\d{1,2})?(?!\d)"
_EUR = r"€|\beur\b|\beuros?\b|евро\b|\beiro\b"
_OTHER = r"\$|£|₽|\busd\b|\bgbp\b|долл\w*|\bdollars?\b|фунт\w*|\bpounds?\b|руб\w*"
_MONTH = r"(?:в|за)\s+месяц|/\s?мес\w*|ежемесячно|per\s+month|a\s+month|/\s?month|/\s?mo\b|monthly|mēnesī|ik mēnesi|/\s?mēn\w*"
_ONCE = r"разово|единоразово|one-?off|one-?time|vienreiz\w*"
_MONEY = re.compile(rf"(?P<c1>{_EUR}|{_OTHER})\s*(?P<n1>{_NUM})|(?P<n2>{_NUM})\s*(?P<c2>{_EUR}|{_OTHER})"
                    rf"|(?P<n3>{_NUM})(?=\s*(?:{_MONTH}))", I)
_THOUSAND = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:k\b|к\b|тыс\.?|тысяч\w*|thousand\b)", I)
_URL = re.compile(r"https?://\S+|\S+@\S+")
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_TURN = re.compile(r"[,;]?\s*\b(?:но|однако|зато|but|however)\b|,\s*bet\b|\btaču\b|;", I)
_NOT_MONEY = re.compile(r"контакт|запрос|сообщени|лид|письм|встреч|contact|message|request|lead|meeting|kontakt|ziņ|vēstul|tikšan|pieprasījum", I)
_BUDGET = re.compile(r"бюджет|budget|сделк|(?:средн\w+|average|typical)\W+(?:\w+\W+)?(?:чек|заказ|проект|order|deal|project|sale)"
                     r"|budžet|darījum|vidēj\w+ (?:čeks|pasūtījum\w*)|apgrozījum|jūs (?:minējāt|rakstījāt|nosaucāt)|оборот|выручк|revenue|вы (?:писали|назвали|указали|упомянули)|you (?:mentioned|wrote|told)", I)
_CASE = re.compile(r"за (?:\w+ )?(?:лид|заявк|встреч)|лид\w* (?:по|стоил)|per (?:\w+ )?(?:lead|meeting|request)|\bcp[alc]\b"
                   r"|\bpar (?:\w+ )?(?:pieteikum|tikšan|kontakt)|piemēr|klienta projekt|кейс|\bcase\b|проект\w* для|для клиента|for a client", I)
_CLAIM = re.compile(rf"\bот\s+\W*\d|\bfrom\s+\W*\d|\bno\s+\W*\d|\bmaksā\b|\bcen[au]\b|сто[ия]т|стоимость|цена|прайс|\bcosts?\b|\bprices?\b|{_MONTH}|{_ONCE}", I)
_EASY = re.compile(r"не вопрос|нет проблем|не проблема|без проблем|no problem|not a problem|why not|почему (?:бы )?(?:и )?нет", I)
_DENY = re.compile(
    r"\bне\s+(?:\w+\s+){0,3}?(?:мо[гж]\w*|смо[гж]\w*|подтвержд\w*|подтверд\w*|вижу|указан\w*|соответств\w*|совпада\w*|хват\w*|"
    r"улож\w*|покр\w*|предлага\w*|действу\w*|доступн\w*|является|значится|наш\w*|провер\w*|нашл\w*|заявлен\w*)"
    r"|\bнет\s+(?:в\s|такой|подтвержд|данных|информации|цены|тарифа)|нельзя|невозможно|недостаточно|отлича"
    r"|(?:сверить|проверить|уточнить|проверит|уточнит|сверит)\s+(?:\w+\s+){0,2}(?:договор|обещ|эт[уи]|цен|услови|сумм)"
    r"|\bne(?:var|varu|varam|spējam|apstiprin\w*|piedāvā\w*|atbilst\w*|pietiek\w*|sedz)\b"
    r"|\bnav\s+(?:\w+\s+){0,2}(?:apstiprin\w*|mūsu|norādīt\w*|pieejam\w*|iespējam\w*|pietiekam\w*)|(?:€|eiro)\W*(?:ir\s+)?(?:mazāk|zem)\b"
    r"|\b(?:can(?:'|’)?t|cannot|can not|unable|not able|couldn(?:'|’)t)\b"
    r"|\b(?:isn|doesn|don|wasn|won)(?:'|’)t\b|\bnot\s+(?:\w+\s+){0,2}(?:confirm|list|match|our|a price|enough|cover|available)"
    r"|(?:€|евро|euros?)\W*(?:в месяц|a month|per month)?\W*(?:это\s+)?(?:ниже|меньше|(?:is\s+)?below|(?:is\s+)?less than)\b|\b(?:verify|check|confirm)\s+(?:\w+\s+){0,2}(?:agreement|promise|terms|price)\s+with", I)
# «не могу показать договор, цена 300 €»: отказ про другое, а цена всё-таки названа
_STILL = re.compile(r"[,:—–](?!\s*(?:что|that|if|если|whether))[^,:—–]*(?:сто[ия]т|цена|\bcosts?\b|price is)", I)
_WORDS = re.compile(r"(?:сто|двести|\w*(?:ста|сот)|тысяч\w*|hundred|thousand|fifty|simt\w*|tūksto\w*)\s+(?:€|евро|euros?|eiro)", I)
_DISCOUNT = re.compile(r"скидк|дешевле|discount|% off|cheaper|atlaid|lētāk", I)
_PERCENT = re.compile(r"(\d+(?:[.,]\d+)?)\s?%")


_TOTAL = re.compile(r"итог|вместе|в сумме|сумма|всего|обе услуги|обе сразу|\bоба\b|\+|\btotal\b|together|combined|\bboth\b|\bsum\b|altogether"
                    r"|\bkopā\b|\bsumm|\babi\b|\babas\b", I)


@lru_cache(maxsize=1)
def table() -> dict[str, dict]:
    raw = yaml.safe_load((ROOT / "config" / "prices.yaml").read_text())["services"]
    return {k: v | {"rx": re.compile(v["words"], I), "not": re.compile(v["not_words"], I) if v.get("not_words") else None}
            for k, v in raw.items()}


@lru_cache(maxsize=1)
def listed() -> frozenset[int]:
    return frozenset(p["eur"] for s in table().values() for p in s["prices"])


def services_in(text: str, around: str = "") -> frozenset[str]:
    """Услуги, названные в тексте. Точная («лендинг») вытесняет общую («сайт»)."""
    got = {k for k, s in table().items() if s["rx"].search(text) and not (s["not"] and s["not"].search(around or text))}
    hidden = {h for k in got for h in table()[k].get("hides", [])}
    return frozenset(got - hidden)


def _value(raw: str) -> float:
    s = re.sub(r"[ \u00a0\u202f\u2009]", "", raw)
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", s):
        s = re.sub(r"[.,]", "", s)
    return float(s.replace(",", "."))


def _plain(text: str) -> str:
    """«1,5 тыс.» и «2k» -> обычное число; ссылки и звёздочки убираем: в адресах есть названия услуг."""
    t = _URL.sub(" ", text or "").replace("*", "")
    return _THOUSAND.sub(lambda m: f"{float(m.group(1).replace(',', '.')) * 1000:.0f} ", t)


def numbers(texts) -> set[float]:
    return {_value(m) for t in texts for m in re.findall(_NUM, _plain(t))}


def _amounts(sentence: str) -> list[tuple[int, int, float, bool]]:
    """(начало, конец, сумма, евро ли это)."""
    out = []
    for m in _MONEY.finditer(sentence):
        raw = m["n1"] or m["n2"] or m["n3"]
        v = _value(raw)
        if m["n3"] and (v < 50 or _NOT_MONEY.search(sentence)):
            continue                      # «20 в месяц» про встречи, а не про деньги
        cur = m["c1"] or m["c2"]
        out.append((m.start(), m.end(), v, not cur or bool(re.fullmatch(_EUR, cur, I))))
    return out


_NAMES_AFTER = re.compile(rf"\W{{0,3}}(?:{_MONTH}|{_ONCE})?[\s)]*(?:за\b|for\b|—|–|:|\()", I)


def _near(sentence: str, spans: list, i: int, used_after: set[int]) -> frozenset[str]:
    """Услуга, к которой относится сумма: «за LinkedIn» сразу после, иначе слева, иначе справа."""
    start, end = spans[i][0], spans[i][1]
    left = sentence[spans[i - 1][1] if i else 0:start]
    right = sentence[end:spans[i + 1][0] if i + 1 < len(spans) else len(sentence)]
    if _NAMES_AFTER.match(right):
        close = re.split(r"[,;]", right, maxsplit=1)[0]
        if got := services_in(close, sentence):
            used_after.add(i)
            return got
    if i - 1 not in used_after and (got := services_in(left, sentence)):
        return got
    if got := services_in(right, sentence):
        used_after.add(i)
        return got
    return frozenset()


def _fits(service: str, value: float, around: str, tail: str) -> bool:
    for p in table()[service]["prices"]:
        if p["eur"] != value or (p.get("needs") and not re.search(p["needs"], around, I)):
            continue
        said = "month" if re.match(rf"\W{{0,3}}(?:{_MONTH})", tail, I) else "once" if re.match(rf"\W{{0,3}}(?:{_ONCE})", tail, I) else None
        if not p.get("unit") or not said or said == p["unit"]:
            return True
    return False


def _is_total(value: float, here: frozenset[str], topic: frozenset[str], sentence: str, talk: str, tail: str) -> bool:
    """«LinkedIn и GEO вместе от 2 100 €»: складываем цены разных услуг с одинаковой оплатой, по одной на услугу.
    here: услуги этого предложения, topic: о чём шла речь, talk: весь ответ и слова клиента («1200 + 900 = 2100?»)."""
    named = _TOTAL.search(sentence) or len(here) > 1 or not here and _TOTAL.search(talk)
    if not named:                      # «LinkedIn стоит 2 100 €»: одна услуга и ни слова про сумму
        return False
    services, around = here | topic, sentence
    for unit, _ in (("month", _MONTH), ("once", _ONCE)):
        other = _ONCE if unit == "month" else _MONTH
        if re.match(rf"\W{{0,3}}(?:{other})", tail, I):
            continue
        sums = {(0.0, 0)}
        for s in services:
            fit = [p for p in table()[s]["prices"] if p.get("unit") == unit]
            base = [p["eur"] for p in fit if not p.get("needs")]
            extra = [p["eur"] for p in fit if p.get("needs") and re.search(p["needs"], around, I)]
            sums |= {(t + b + e, n + 1 + bool(e)) for t, n in sums for b in base[:1] for e in (0, *extra)}
        if any(n >= 2 and t == value for t, n in sums):
            return True
    return False


def _in_document(value: float, services: frozenset[str], docs: list[str]) -> bool:
    """Подтверждённый документ менеджера новее прайса. Но его цена тоже относится к своей услуге."""
    for doc in docs:
        about = services_in(_plain(doc))
        for s in _SENTENCE.split(_plain(doc)):
            if any(v == value for _, _, v, _ in _amounts(s)):
                own = services_in(s) or about
                if not services or not own or own & services:
                    return True
    return False


def priced(line: str, chosen: frozenset[str]) -> list[tuple[float, bool, bool]]:
    """Для письма с предложением: (сумма, подходит ли к услуге рядом, названа ли услуга).
    chosen: услуги этого предложения. Чужая валюта не подходит никогда."""
    out = []
    for sentence in _SENTENCE.split(_plain(line)):
        spans, used = _amounts(sentence), set()
        for i, (_, end, v, euro) in enumerate(spans):
            services = _near(sentence, spans, i, used) or services_in(sentence)
            fits = euro and any(_fits(s, v, sentence, sentence[end:end + 24]) and not _of_narrower(s, v, chosen)
                                for s in services)
            out.append((v, fits, bool(services) or not euro))
    return out


def _of_narrower(service: str, value: float, chosen: frozenset[str]) -> bool:
    """«LinkedIn 1 900 €»: 1 900 — цена связки LinkedIn + email, и для одного канала она не годится."""
    t = table()
    narrower = [k for k in t if service in t[k].get("hides", []) and any(p["eur"] == value for p in t[k]["prices"])]
    return bool(narrower) and not chosen & set(narrower)


def check(reply: str, found: list[str] = (), said: list[str] = (), docs: list[str] = ()) -> list[str]:
    """Проблемы с ценами. found: куски с сайта, said: слова клиента, docs: подтверждённые документы менеджера."""
    lead = numbers(said)
    site = {v for t in found for s in _SENTENCE.split(_plain(t)) for _, _, v, _ in _amounts(s)}
    unknown, wrong, discount, words = [], [], [], False
    talk = " ".join([*said[-2:], reply])
    # если рядом с суммой услуги нет, берём те, о которых шла речь: «LinkedIn за 300?» -> «Да, 300 €»
    topic = frozenset().union(*(services_in(_plain(t)) for t in said))
    for sentence in _SENTENCE.split(_plain(reply)):
        spans, used = _amounts(sentence), set()
        spoken = _WORDS.search(sentence)
        if spoken and not _DENY.search(sentence) and not _BUDGET.search(sentence):
            words = True
        here = services_in(sentence)
        cuts = [0, *(m.start() for m in _TURN.finditer(sentence)), len(sentence)]
        fits_here = False
        pending = []
        for i, (start, end, v, euro) in enumerate(spans):
            a = max(c for c in cuts if c <= start)
            clause = sentence[a:min(c for c in cuts if c >= end)]
            named = _near(sentence, spans, i, used)
            services = named or here or topic
            no = _DENY.search(clause)
            deny = bool(no) and not _EASY.search(clause) and not _STILL.search(clause[no.end():max(no.end(), start - a)])
            if deny and (v in lead or v in site or v in listed()):
                continue
            own = bool(_BUDGET.search(clause)) and v in lead
            if not euro:
                if not own and v not in site:
                    unknown.append(v)
                continue
            if any(_fits(s, v, sentence, sentence[end:end + 24]) for s in services) or _in_document(v, services, docs):
                fits_here = True
                continue
            if _is_total(v, here, topic, sentence, talk, sentence[end:end + 24]):
                continue
            if own:
                floors = [min(p["eur"] for p in table()[s]["prices"] if not p.get("needs")) for s in named]
                if floors and v < min(floors):
                    pending.append(v)         # «с бюджетом 300 € запустим LinkedIn»
                continue
            if services:
                claim = named and _CLAIM.search(clause) and not _CASE.search(clause)
                if v in site and v not in listed() and not claim or v in site and _CASE.search(clause):
                    continue
                (wrong if v in listed() or v in site else unknown).append(v)
            elif v not in listed() and v not in site:
                unknown.append(v)
        topic |= here
        if not fits_here:
            for v in pending:
                (wrong if v in listed() else unknown).append(v)
        if _DISCOUNT.search(sentence) and not (_DENY.search(sentence) and not _EASY.search(sentence)):
            ok = {p for d in docs for p in _PERCENT.findall(d)}
            discount += [p for p in _PERCENT.findall(sentence) if p not in ok]
    out = []
    for code, vals in (("price_not_in_kb", unknown), ("price_wrong_service", wrong)):
        if vals:
            out.append(f"{code}:" + ",".join(f"{v:g}" if v < 1e6 else f"{v:.0f}" for v in sorted(set(vals))))
    if words:
        out.append("price_in_words")
    if discount:
        out.append("discount:" + ",".join(sorted(set(discount))))
    return out
