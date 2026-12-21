"""Кого представляет бот. bluewhite (по умолчанию) = агентство, automation = автоматизации Марии.
Тексты второго режима лежат в config/seller_automation.yaml, знания в kb/automation/cards.yaml."""

import re
from functools import lru_cache

import yaml

from app.settings import ROOT, get_settings


@lru_cache
def conf() -> dict:
    if get_settings().seller == "bluewhite":
        return {}
    return yaml.safe_load((ROOT / "config" / "seller_automation.yaml").read_text())


def brand(text: str) -> str:
    """Имя продавца в готовых письмах и текстах."""
    c = conf()
    if not c:
        return text
    own = c["brand"] if any("а" <= ch <= "я" for ch in text.lower()) else c["brand_en"]
    return (text.replace("Демо Марии Ивановой, не официальный продукт Blue White.", "")
            .replace("Marijas Ivanovas demo, nav oficiāls Blue White produkts.", "")
            .replace("A demo by Maria Ivanova, not an official Blue White product.", "")
            .replace("Blue White Agency", own).replace("Blue White", own))


@lru_cache
def cards() -> dict:
    return yaml.safe_load((ROOT / "kb" / "automation" / "cards.yaml").read_text())


def price_text(x: dict) -> str:
    lo, hi = (f"{v:,}".replace(",", " ") for v in x["eur"])
    return f"{lo}–{hi} €, срок {x['weeks'][0]}–{x['weeks'][1]} нед."


# по каким словам понятно, о какой автоматизации речь (ru, en, lv)
_NAMED = {"sales_assistant": r"ассистент|assistant|asistent", "booking": r"запис|брон|book|appointment|pierak|rezerv",
          "lead_intake": r"заяв|обращени|\bcrm\b|\bleads?\b|request|inquir|enquir|pieteikum",
          "team_control": r"отч[её]т|контрол|фото|report|photo|check|atskait|kontrol", "payments": r"оплат|подписк|payment|subscri|maksāj|abonem",
          "support": r"поддержк|support|maint|atbalst|uzturē"}
_TO = r"\s*(?:€|eur\w*|евро|eiro)?\s*(?:–|—|-|до|to|and|līdz|и)\s*€?\s*"
_TIME = r"(?P<unit>недел|нед\b|week|nedēļ|дн[яей]|день|days?\b|dien|месяц|months?\b|mēne)"
_TERM = re.compile(rf"(?P<a>\d+)(?:{_TO}(?P<b>\d+))?[\s-]*{_TIME}", re.IGNORECASE)
_TERM_CLAIM = re.compile(r"срок|займ[её]т|готов|сдела|запуст|успе|\btakes?\b|ready|deliver|timeline|launch|build|termiņ|prasa|gatav", re.IGNORECASE)


def price_problems(reply: str, said: list[str]) -> list[str]:
    """Проходит только вилка целиком и только рядом со своей автоматизацией. «От 900 €» без верхней границы не проходит:
    клиент запомнит одну нижнюю цифру. Сумма клиента проходит, только если названа его бюджетом или отклонена."""
    from app import prices
    listed = {tuple(map(float, x["eur"])): x["id"] for x in cards()["prices"]} | {tuple(map(float, cards()["support_eur_month"])): "support"}
    weeks = {tuple(x["weeks"]): x["id"] for x in cards()["prices"]}
    lead, out, text = prices.numbers(said), [], prices._plain(reply)
    everywhere = {k for k, p in _NAMED.items() if re.search(p, text, re.IGNORECASE)} or {k for k, p in _NAMED.items() if re.search(p, " ".join(said), re.IGNORECASE)}
    for part in prices._SENTENCE.split(text):
        named = {k for k, p in _NAMED.items() if re.search(p, part, re.IGNORECASE)} or everywhere
        for start, end, value, euro in prices._amounts(part):
            before = re.search(rf"({prices._NUM}){_TO}$", part[:start], re.IGNORECASE)
            pair = (prices._value(before.group(1)), value) if before else None
            after = re.match(rf"{_TO}(?:{prices._NUM})", part[end:], re.IGNORECASE)   # «900 € – 2 500 €»: проверим на второй сумме
            if after and not before:
                continue
            if pair in listed and euro:
                if named and listed[pair] not in named:
                    out.append(f"price_wrong_service:{value:g}")
            elif not (value in lead and (prices._BUDGET.search(part) or prices._DENY.search(part))):
                out.append(f"price_not_in_kb:{value:g}")
        for m in _TERM.finditer(part) if _TERM_CLAIM.search(part) else []:
            pair = (int(m["a"]), int(m["b"] or 0))
            ok = m["unit"].lower().startswith(("нед", "week", "ned")) and pair in weeks
            if not ok and not {float(m["a"])} <= lead:
                out.append(f"term_not_in_kb:{m['a']}")
    return out


def pages() -> list[dict]:
    """Карточка целиком = один кусок поиска. Неподтверждённые (ready: false) не попадают вовсе."""
    c, out = cards(), []
    sol, dom = ({x["id"]: x for x in c[k]} for k in ("solutions", "domains"))

    def add(kind: str, title: str, text: str) -> None:
        out.append({"url": "", "lang": "ru", "kind": kind, "title": title, "text": text})

    for x in c["solutions"]:
        add("solution", x["title"], (f"Что делает: {x['does']}\nПроблема: {x['problem']}\nКак работает: {x['how']}\nУстройство: {x['tech']}\n"
                                     f"При сбое: {x['failure']}\nЧто нужно от клиента: {x['needs']}\nКому не подходит: {x['not_for']}"))
    for x in c["domains"]:
        add("domain", x["title"], f"Отрасль: {x['words']}\nГде теряют время: {x['pains']}\nПравила: {x['rules']}")
    for x in c["plays"]:
        s, d = sol[x["solution"]], dom[x["domain"]]
        add("play", f"{s['title']}: {d['title']}", f"Отрасль: {d['words']}\nПредложение: {x['offer']}\nПервый шаг: {x['first_step']}")
    for x in c["prices"]:
        add("price", f"Сколько стоит: {sol[x['id']]['title']}",
            f"{sol[x['id']]['title']}: стоимость и цена первой версии {price_text(x)} Зависит от: {x['depends']}. Точную сумму и срок называет Мария после бесплатного разбора.")
    for x in c["integrations"]:
        add("integration", f"Интеграция: {x['title']}", x["text"])
    for x in c["process"]:
        add("process", x["title"], x["text"])
    for x in c["cases"]:
        if x.get("ready"):
            add("case", f"Пример: {x['title']}", x["text"])
    return out


def solutions_for(domain: str | None, solution: str | None) -> dict:
    """Точный выбор по меткам: одинаковые карточки разных отраслей поиск по смыслу путает."""
    c = cards()
    sol, dom = ({x["id"]: x for x in c[k]} for k in ("solutions", "domains"))
    cost = {x["id"]: price_text(x) for x in c["prices"]}
    plays = [p for p in c["plays"] if (not domain or p["domain"] == domain) and (not solution or p["solution"] == solution)]
    out = {"domain": {k: dom[domain][k] for k in ("title", "pains", "rules", "ask")} if domain in dom else None, "automations": []}
    if domain and plays:
        out["automations"] = [{"type": sol[p["solution"]]["title"], "offer": p["offer"], "first_step": p["first_step"],
                               "problem": sol[p["solution"]]["problem"], "not_for": sol[p["solution"]]["not_for"],
                               "ask": sol[p["solution"]]["ask"],
                               "price_if_asked": cost[p["solution"]]} for p in plays]
        out["note"] = "Pick the ONE that solves the problem they named."
    elif solution in sol:
        out["automations"] = [{k: sol[solution][k] for k in ("title", "does", "how", "needs", "not_for", "ask")} | {"price_if_asked": cost[solution]}]
        out["note"] = "No ready card for this industry: say Maria will confirm the fit."
    else:
        out["automations"] = [{"title": s["title"], "does": s["does"]} for s in c["solutions"]]
        out["note"] = "No card for this industry. Name the closest type honestly and say Maria will confirm the fit."
    return out
