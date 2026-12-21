"""Скоринг лида 0-100 по правилам ICP (docs/bluewhite_proposal_v2.md, дополнение 2, раздел 3).
Правила, а не модель: результат объясним и одинаков при каждом пересчёте."""

import re

from app import seller

FACT_KEYS = ("name", "company", "website", "niche", "is_b2b", "market", "budget_eur_month", "deal_size_eur",
             "role", "process", "volume", "current_tools", "has_outbound_team", "timeline_months", "expects_guarantees", "wants_free_work", "timezone")

MARKETS = re.compile(
    r"\b(eu|uk|us|usa)\b|europ|европ|german|deutsch|герман|brit|англи|великобрит|франц|franc|spain|испан"
    r"|ital|итал|scandinav|скандинав|swed|швец|norw|норв|denm|дани|finl|финл|netherl|нидерл|holland|голланд"
    r"|baltic|балти|latvi|латв|lithuan|литв|estoni|эстон|poland|polish|польш|austri|австр|switzerl|швейц"
    r"|belgi|бельг|ireland|ирланд|америк|america|сша|canada|канад|czech|чех", re.IGNORECASE)
LEADER = re.compile(r"owner|founder|co-?founder|ceo|coo|cmo|\bmd\b|\bchief\b|managing|director|head|partner|president"
                    r"|владел|основател|сооснов|директор|руководит|генеральн|партн[её]р|собственник", re.IGNORECASE)
NOISE_TYPES = {"vendor_spam", "jobseeker"}


def _num(v) -> float | None:
    if v in (None, "", "null"):
        return None
    try:
        return float(str(v).replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def _bool(v) -> bool | None:
    s = str(v).strip().lower() if v is not None else ""
    if s in ("true", "1", "yes", "да"):
        return True
    if s in ("false", "0", "no", "нет"):
        return False
    return None


def score(facts: dict) -> tuple[int, list[str]]:
    """Вернуть (балл, причины). facts: значения как строки из lead_facts или как обычные типы."""
    if facts.get("lead_type") in NOISE_TYPES:
        return 0, [f"не клиент: {facts['lead_type']}"]
    pts, why = 0, []

    def add(n: int, reason: str) -> None:
        nonlocal pts
        pts += n
        why.append(f"{n:+d} {reason}")

    if seller.conf():   # автоматизации: важны процесс и объём, а не рынок и свой outbound
        for key, n, reason in (("process", 25, "назван процесс"), ("volume", 15, "назван объём"),
                               ("current_tools", 10, "названы программы"), ("budget_eur_month", 20, "назван бюджет")):
            if facts.get(key) not in (None, "", "null"):
                add(n, reason)
        if LEADER.search(facts.get("role") or ""):
            add(20, "пишет владелец или руководитель")
        if (t := _num(facts.get("timeline_months"))) is not None and t <= 3:
            add(10, "срок до 3 месяцев")
        if _bool(facts.get("expects_guarantees")):
            add(-15, "ждёт гарантий результата")
        if _bool(facts.get("wants_free_work")):
            add(-15, "просит бесплатную работу")
        return max(0, min(100, pts)), why

    b2b = _bool(facts.get("is_b2b"))
    budget = _num(facts.get("budget_eur_month"))
    deal = _num(facts.get("deal_size_eur"))
    timeline = _num(facts.get("timeline_months"))
    team = _bool(facts.get("has_outbound_team"))
    market = facts.get("market") or ""
    role = facts.get("role") or ""

    if b2b:
        add(20, "B2B")
    if deal is not None and deal >= 5000:
        add(10, "чек от 5 000 €")
    if team is False:
        add(10, "нет своего outbound-отдела")
    if budget is not None and budget >= 1200:
        add(20, "бюджет от 1 200 €/мес")
    if market and MARKETS.search(market):
        add(15, "рынок ЕС/UK/США")
    if role and LEADER.search(role):
        add(15, "пишет владелец или руководитель")
    if timeline is not None and timeline <= 3:
        add(10, "срок до 3 месяцев")

    if b2b is False and (budget is None or budget < 1200):
        add(-20, "B2C с малым бюджетом")
    if _bool(facts.get("expects_guarantees")):
        add(-15, "ждёт гарантий результата")
    if _bool(facts.get("wants_free_work")):
        add(-15, "просит бесплатную работу")
    if budget is not None and budget < 300:
        add(-15, "бюджет меньше минимального прайса")

    return max(0, min(100, pts)), why


EN = {"назван процесс": "process named", "назван объём": "volume named", "названы программы": "current tools named",
      "назван бюджет": "budget named", "чек от 5 000 €": "deal size from 5 000 €", "нет своего outbound-отдела": "no outbound team of their own",
      "бюджет от 1 200 €/мес": "budget from 1 200 €/mo", "рынок ЕС/UK/США": "EU/UK/US market",
      "пишет владелец или руководитель": "owner or executive", "срок до 3 месяцев": "starts within 3 months",
      "B2C с малым бюджетом": "B2C with a small budget", "ждёт гарантий результата": "expects guaranteed results",
      "просит бесплатную работу": "asks for free work", "бюджет меньше минимального прайса": "budget below the price list",
      "не клиент: vendor_spam": "not a client: vendor spam", "не клиент: jobseeker": "not a client: job seeker"}


def in_english(why: list[str]) -> list[str]:
    """Причины балла для панели: она на английском."""
    out = []
    for w in why:
        head, _, tail = w.partition(" ")
        out.append(f"{head} {EN.get(tail, tail)}" if head[:1] in "+-" else EN.get(w, w))
    return out


def label(points: int) -> str:
    return "hot" if points >= 70 else "warm" if points >= 40 else "cold"
