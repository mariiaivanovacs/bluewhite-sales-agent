"""Сделки на экране CRM: возможные дубли, сумма без двойного счёта, итог прошедшего звонка.

Одинаковая компания не доказывает, что это один человек: ничего не склеиваем сами, решает менеджер.
Факты с приставкой crm_ не видны ни гостю в панели, ни модели.
"""

import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime

RESULT_KEY, APART_KEY = "crm_call_result", "crm_not_duplicate"
# ключ: (подпись, этап сделки в HubSpot)
RESULTS = {"interested": ("Call held, still interested", "qualifiedtobuy"),
           "no_show": ("Did not come to the call", "qualifiedtobuy"),
           "won": ("Became a client", "closedwon"),
           "lost": ("Not going ahead", "closedlost")}
CLOSED = {"closedwon", "closedlost"}
_LEGAL = {"sia", "as", "ltd", "limited", "llc", "inc", "gmbh", "ag", "uab", "ou", "oü", "oy", "ab", "bv", "sl",
          "srl", "ooo", "ооо", "ип", "ао"}


def company_key(name: str | None) -> str:
    """«SIA Nordpump», «nordpump ltd.» и «Nordpump» = одна компания. Пусто, если названия нет."""
    words = re.findall(r"\w+", (name or "").casefold())
    return " ".join([w for w in words if w not in _LEGAL] or words)


def apart(facts: dict) -> set[int]:
    """Лиды, про которых менеджер сказал «это другой клиент»."""
    return {int(x) for x in (facts.get(APART_KEY) or "").split(",") if x.strip().isdigit()}


def same(a: dict, b: dict) -> bool:
    """Похожи ли две карточки: {id, facts, marked}. marked = пометка possible_duplicate_of."""
    if a["id"] == b["id"] or b["id"] in apart(a["facts"]) or a["id"] in apart(b["facts"]):
        return False
    if b["id"] == a["marked"] or a["id"] == b["marked"]:
        return True
    key = company_key(a["facts"].get("company"))
    return bool(key) and key == company_key(b["facts"].get("company"))


def duplicates(cards: list[dict]) -> dict[int, list[int]]:
    """Для каждой карточки: на кого она похожа."""
    out: dict[int, list[int]] = {c["id"]: [] for c in cards}
    for i, a in enumerate(cards):
        for b in cards[i + 1:]:
            if same(a, b):
                out[a["id"]].append(b["id"])
                out[b["id"]].append(a["id"])
    return out


def counted_once(amounts: dict[int, int], dups: dict[int, list[int]]) -> set[int]:
    """Какие сделки входят в сумму: из каждой группы похожих одна, с самой большой суммой (при равенстве старшая)."""
    left, keep = set(amounts), set()
    while left:
        group, todo = set(), [left.pop()]
        while todo:
            x = todo.pop()
            group.add(x)
            near: Iterable[int] = (y for y in dups.get(x, []) if y in left)
            for y in list(near):
                left.discard(y)
                todo.append(y)
        keep.add(min(group, key=lambda x: (-amounts[x], x)))
    return keep


def call_result(facts: dict) -> dict | None:
    """Итог именно этой встречи: если звонок перенесли или назначили новый, старый итог к нему не относится."""
    try:
        r = json.loads(facts.get(RESULT_KEY) or "{}")
    except ValueError:
        return None
    if r.get("result") not in RESULTS or not facts.get("meeting_at") or r.get("for") != facts["meeting_at"]:
        return None
    label, stage = RESULTS[r["result"]]
    return {"key": r["result"], "label": label, "note": r.get("note") or "", "at": r.get("at"), "dealstage": stage}


def pack_result(facts: dict, result: str, note: str, now: datetime | None = None) -> str:
    """Записать итог. ValueError, если звонка не было или он ещё впереди."""
    now = now or datetime.now(UTC)
    if not facts.get("meeting_at"):
        raise ValueError("This lead has no call.")
    if datetime.fromisoformat(facts["meeting_at"]) > now:
        raise ValueError("The call has not started yet.")
    return json.dumps({"result": result, "note": note, "for": facts["meeting_at"],
                       "at": now.isoformat(timespec="seconds")}, ensure_ascii=False)
