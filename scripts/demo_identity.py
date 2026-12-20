"""Проводит одного лида веб -> Telegram -> почта и печатает его единую ленту из базы.
Запуск: uv run python scripts/demo_identity.py  (пишет в локальную базу bw, демо-данные)."""

import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))  # чтобы работал запуск из корня проекта


from app import identity as idn
from app.db import session

with session() as db:
    lead = idn.resolve_lead(db, "web", "demo-web-session")
    idn.add_message(db, lead.id, "web", "in", "Здравствуйте, нужна лидогенерация на рынок UK, B2B.")
    idn.add_message(db, lead.id, "web", "out", "Расскажите про продукт и средний чек. Удобнее продолжить в Telegram?")
    token = idn.issue_handoff(db, lead.id, "telegram")
    print(f"web lead #{lead.id}, ссылка: t.me/<бот>?start={token[:6]}…")

with session() as db:
    tg_lead = idn.redeem_handoff(db, token, "telegram", "100200300")
    idn.add_message(db, tg_lead.id, "telegram", "in", "Да, тут удобнее. Чек ~8 000 €, продаём HVAC.")
    idn.add_message(db, tg_lead.id, "telegram", "out", "Пришлю предложение на почту. Какой адрес?")
    code = idn.request_email_code(db, tg_lead.id, "demo.lead@example.com")
    print(f"telegram -> тот же лид #{tg_lead.id}; код на почту отправлен (в демо: {code})")

with session() as db:
    em_lead = idn.verify_email_code(db, tg_lead.id, code)
    idn.add_message(db, em_lead.id, "email", "out", "Предложение: B2B outreach, от 1 200 €/мес…")
    idn.add_message(db, em_lead.id, "email", "in", "Спасибо, давайте созвонимся.")
    print(f"email -> тот же лид #{em_lead.id}; каналы: {idn.channels_of(db, em_lead.id)}")
    print(f"отвечать в: {idn.reply_channel(db, em_lead.id)}\n--- единая лента ---")
    for m in idn.thread(db, em_lead.id):
        print(f"{m.channel:9} {'→' if m.direction == 'out' else '←'} {m.text}")
