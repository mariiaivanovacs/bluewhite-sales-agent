"""Этапы продажи: куда вести разговор и можно ли сейчас предлагать звонок.

Считает код, не модель: по фактам о лиде, номеру сообщения лида и сигналу из последнего сообщения.
Главный принцип — сначала ответ на то, что человек спросил, потом шаг вперёд; звонок не навязываем.
Случаи и проверки: docs/stages_and_safety.md.
"""

import re
from dataclasses import dataclass

from app import seller

STAGES = ("contact", "diagnosis", "qualify", "solution", "objections", "book", "booked", "nurture", "manager",
          "follow_up")
SIGNALS = ("none", "wants_call", "wants_human", "not_ready", "declined_call", "objection", "complaint",
           "existing_client")
QUIET_TURNS = 3      # после «не готов» / отказа от звонка столько сообщений лида звонок не предлагаем
OFFER_PAUSE = 2      # после предложения звонка столько сообщений лида не повторяем его
BOOK_SCORE = 60
COLD_SCORE = 30
NEVER = -99

# Быстрая догадка о сигнале до ответа лёгкой модели: по ней строится первый вызов основной модели.
_GUESS = [
    ("complaint", r"жалоб|возмущ|обман(ули|ываете)|верните деньги|ужасн|refund|sūdz|krāpnie|complain|scam|terrible"),
    ("declined_call", (r"(не|no|don'?t)\s+(нужно|надо|хочу|want|need)\s+(\w+\s+)?(звон|созвон|встреч|call|meeting)"
                      r"|без (звонк|созвон)|bez zvan|negribu zvan|no calls?\b|только (в )?(чат|переписк|почт)")),
    ("wants_human", (r"(dzīv\w*|īst\w*) (cilvēk|menedžer)|(живо\w*|настоящ\w*)\s+(человек|менеджер)|позовите|соедините с|переключите на"
                    r"|\b(human|real person|talk to (a|the) manager)\b")),
    ("wants_call", (r"(давайте|можно|хочу|готов\w*|запишите)\s+(\w+\s+)?(созвон|звон|встреч)|позвоните|piezvaniet|sazvan(āmies|īties)|(gribu|varam|varētu) \w*\s?(zvan|tikties)"
                   r"|(book|schedule|set up)\s+(a\s+)?(call|meeting)|let'?s (talk|call)|call me")),
    ("not_ready", (r"просто (смотр|изуча|интерес|присматр|сравнива)|присматрива|пока не (готов|планир)|не сейчас|позже|после (нового года|праздник)"
                  r"|подума(ю|ем)|tikai skat(os|āmies)|pagaidām ne|padomā(šu|sim)|just (looking|browsing)|not (ready|now)|maybe later|next (year|quarter)")),
    ("objection", (r"гарант|дорого|обманыва|не работа(ет|л)|сожж|забан|заблокир|спам|почему не (свой|нанять)"
                  r"|garant|dārg|nestrādā|guarantee|too expensive|expensive|burn (our|the) domain|get banned|doesn'?t work|why not hire")),
]
_GUESS_RE = [(s, re.compile(p, re.IGNORECASE)) for s, p in _GUESS]
CALL_OFFER = re.compile(r"созвон|звон(ок|ка|ке)|встреч[аеуи]|консультаци|слот|zvan(s|u|am|ā|iet)\b|tikšan|konsultācij|calendar|календар|\bcall\b|meeting"
                        r"|book a|30[- ]минут|30[- ]minute", re.IGNORECASE)

NEXT_STEP = {
    "contact": "Answer what they asked first. Then ask what their company does and who it sells to.",
    "diagnosis": "Answer what they asked first. Then understand the situation: which market they target and "
                 "where their clients come from today (or what they tried). Ask about the problem before money.",
    "qualify": "Answer what they asked first. Then ask ONE of the missing qualifiers ({missing}), the most "
               "natural one for this moment.",
    "solution": "Answer what they asked first. Then suggest ONE fitting service and, if the knowledge base has "
                "one, ONE public case from a close niche or market. Not the whole price list.",
    "objections": "They raised a concern. Answer it calmly using the objection playbook and the knowledge base, "
                  "no promises, no push. Then move the conversation on: end with ONE question about THEIR situation that helps "
                  "with this very concern (what they tried, what result would count, who would handle replies), or, if they have "
                  "not heard it yet, the price of the service in question or what happens first. Never end by asking whether "
                  "that answers their question or is clear enough.",
    "book": "Answer what they asked first. Then suggest the free 30-minute market assessment call with a manager "
            "in one sentence and ask which day suits them. One offer, no pressure. If they already want a call or "
            "named a day, show times from calendar_free_slots; when they pick one, book it with calendar_book.",
    "booked": "The meeting is already booked (meeting_booked). Answer what they asked; do not suggest another call. "
              "If they want to move or cancel it, point to the link in the invitation email or call handoff_to_manager.",
    "nurture": "Be helpful and polite: answer, point to the public prices or a useful resource from the knowledge "
               "base. Do not suggest a call.",
    "manager": "Do not sell. Acknowledge briefly, call handoff_to_manager with the reason, and tell them a manager "
               "will reply in this conversation.",
    "follow_up": "Answer what they asked first.",
}
NEXT_STEP |= seller.conf().get("next_step", {})
SITUATION = "process" if seller.conf() else "market"   # без чего рано говорить о решении


@dataclass
class Plan:
    stage: str
    next_step: str
    may_offer_call: bool
    why: str            # почему так: видно в трассе и подсказке модели
    resume_stage: str   # куда вернуться после возражения


def guess_signal(text: str) -> str:
    for s, rx in _GUESS_RE:
        if rx.search(text or ""):
            return s
    return "none"


def _known(f: dict, k: str) -> bool:
    return f.get(k) not in (None, "", "null", "None")


def _int(v, default: int = NEVER) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _booked(f: dict) -> bool:
    at = f.get("meeting_at")
    if not at:
        return False
    from datetime import UTC, datetime
    try:
        return datetime.fromisoformat(at) > datetime.now(UTC)
    except ValueError:
        return False


def base_stage(f: dict) -> tuple[str, list[str]]:
    """Этап только по фактам: что уже известно о бизнесе."""
    if not (_known(f, "niche") or _known(f, "company") or _known(f, "website")):
        return "contact", []
    if not _known(f, SITUATION):
        return "diagnosis", []
    names = [name for k, name in (("budget_eur_month", "budget"), ("timeline_months", "timeline"),
                                  ("role", "their role / who decides")) if not _known(f, k)]
    if len(names) >= 2:
        return "qualify", names
    return "solution", names


def plan(f: dict, signal: str, turn: int) -> Plan:
    """f — факты лида (строки), signal — сигнал этого сообщения, turn — номер сообщения лида (с 1)."""
    signal = signal if signal in SIGNALS else "none"
    score = _int(f.get("score"), 0)
    base, missing = base_stage(f)

    if signal in ("complaint", "existing_client", "wants_human"):
        return Plan("manager", NEXT_STEP["manager"], False, f"signal={signal}", base)
    if _booked(f):  # встреча уже назначена: не предлагаем новую, отвечаем по делу
        return Plan("booked", NEXT_STEP["booked"], False, "meeting already booked", base)
    if signal == "wants_call":  # человек сам попросил: его желание важнее оценки и пауз
        return Plan("book", NEXT_STEP["book"], True, "they asked for a call", base)

    not_ready = turn if signal == "not_ready" else _int(f.get("not_ready_turn"))
    declined = turn if signal == "declined_call" else _int(f.get("call_declined_turn"))
    offered = _int(f.get("call_offered_turn"))
    quiet_reason = None
    if turn - declined < QUIET_TURNS:
        quiet_reason = "they declined a call recently; do not suggest one"
    elif turn - not_ready < QUIET_TURNS:
        quiet_reason = "they said they are not ready yet; do not suggest a call, be useful instead"
    elif turn - offered <= OFFER_PAUSE:
        quiet_reason = "a call was already suggested recently; do not repeat the offer"

    if signal == "objection":
        return Plan("objections", NEXT_STEP["objections"], False, "concern raised", base)

    qualified = base == "solution"
    if score >= BOOK_SCORE and not quiet_reason:
        return Plan("book", NEXT_STEP["book"], True, f"score {score} >= {BOOK_SCORE}", base)
    if qualified and score < COLD_SCORE:
        return Plan("nurture", NEXT_STEP["nurture"], False, f"score {score} < {COLD_SCORE}", base)

    step = NEXT_STEP[base].format(missing=", ".join(missing) or "none")
    why = quiet_reason or (f"score {score} < {BOOK_SCORE}: not qualified for a call yet" if score < BOOK_SCORE
                           else "")
    return Plan(base, step, False, why, base)


def note(p: Plan) -> str:
    """Строки для подсказки модели (developer-сообщение)."""
    call = ("You MAY suggest the call in this reply (once, softly, at the end)." if p.may_offer_call
            else f"Do NOT suggest a call or meeting in this reply ({p.why or 'not the right moment'}).")
    return f"sales_stage: {p.stage}\nnext_step: {p.next_step}\ncall_rule: {call}"


def offered_call(reply: str) -> bool:
    return bool(CALL_OFFER.search(reply or ""))


def remember(f_set, p: Plan, signal: str, turn: int, reply: str) -> None:
    """Сохранить этап и счётчики после ответа. f_set(key, value) пишет факт лида."""
    f_set("stage", p.stage)
    f_set("last_signal", signal)
    if signal == "not_ready":
        f_set("not_ready_turn", str(turn))
    if signal == "declined_call":
        f_set("call_declined_turn", str(turn))
    if signal == "wants_call":  # передумал: снимаем паузы
        f_set("call_declined_turn", str(NEVER))
        f_set("not_ready_turn", str(NEVER))
    if p.may_offer_call and offered_call(reply):
        f_set("call_offered_turn", str(turn))
