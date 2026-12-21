"""Оформление писем. Основа всегда текст: его пишет агент, правит менеджер, его видно в панели.
HTML строится из того же текста, поэтому правка менеджера не может потеряться в оформлении.

Виды: code (код в рамке), proposal (карточка услуги), reply (обычное письмо, как от человека).
Стили прямо в тегах и таблицы: почтовые программы не понимают обычный CSS.
"""

import re
from html import escape
from pathlib import Path

LOGO = Path(__file__).parent.parent / "design" / "assets" / "bw-logo.png"
LOGO_CID = "bw-logo"
F = "font-family:Montserrat,Arial,Helvetica,sans-serif;"
NAVY, BLUE, MUTED, LINE, SOFT = "#082845", "#09608E", "#467191", "#CFE2EF", "#EDF7FD"
TABLE = '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"'

_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)|(https?://[^\s<>\"]+)")
_STEP = re.compile(r"^(\d+)[.)]\s+(.+)$")
_BULLET = re.compile(r"^[-•*]\s+(.+)$")
_FACT = re.compile(r"^([^\W\d_][\w ]{1,24}):\s+(.+)$")


def plain(text: str) -> str:
    """Текстовая версия: без звёздочек разметки."""
    return re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text)


def _words(text: str) -> str:
    t = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", escape(text))
    return re.sub(r"(?<=\d) (?=€|\d{3}\b)", "&nbsp;", t)


def _inline(text: str) -> str:
    """Экранировать, потом ссылки и **жирный**. Ссылки только http(s)."""
    out, at = [], 0
    for m in _LINK.finditer(text):
        name, url = (m[1], m[2]) if m[2] else (None, m[3].rstrip(".,;:!?)"))
        out.append(_words(text[at:m.start()]))
        shown = name or re.sub(r"^https?://(www\.)?|/$", "", url)
        out.append(f'<a href="{escape(url)}" style="color:{BLUE};overflow-wrap:anywhere">{escape(shown)}</a>')
        at = m.end() if m[2] else m.start() + len(url)
    return "".join(out) + _words(text[at:])


def _p(html: str, size: int = 16, color: str = NAVY, bottom: int = 16) -> str:
    return f'<p style="margin:0 0 {bottom}px;{F}font-size:{size}px;line-height:1.6;color:{color}">{html}</p>'


def _rows(rows: list[tuple[str, str]], width: int, label: str) -> str:
    return "".join(f'<tr><td width="{width}" valign="top" style="{F}{label}padding:0 8px 8px 0">{a}</td>'
                   f'<td valign="top" style="{F}font-size:15px;line-height:1.5;color:{NAVY};padding:0 0 8px">{b}</td></tr>'
                   for a, b in rows)


def _code(line: str) -> str | None:
    if not (m := re.fullmatch(r"(.+): (\d{6})", line)):
        return None
    return (_p(escape(m[1]), bottom=10) + f'{TABLE} style="margin:0 0 20px"><tr><td align="center" bgcolor="{SOFT}" '
            f'style="background-color:{SOFT};border:1px solid {LINE};border-radius:14px;padding:20px 12px;{F}font-size:34px;'
            f'line-height:1.2;font-weight:bold;letter-spacing:4px;color:{NAVY}">{m[2]}</td></tr></table>')


def _card(lines: list[str]) -> str | None:
    """Услуга: название, цена, этапы."""
    steps = [_STEP.match(x) for x in lines[1:]]
    if not steps or not all(steps):
        return None
    name, _, price = lines[0].rpartition(" — ")
    if not name:
        name, price = price, ""
    head = f'<div style="{F}font-size:18px;line-height:1.35;font-weight:bold;color:{BLUE}">{_inline(name)}</div>'
    head += (f'<div style="{F}font-size:24px;line-height:1.3;font-weight:bold;color:{NAVY};padding:6px 0 0">{_words(price)}</div>'
             if price else "")
    rows = _rows([(m[1], _inline(m[2])) for m in steps], 20, f"font-size:15px;line-height:1.5;font-weight:bold;color:{BLUE};")
    return (f'{TABLE} style="border:1px solid {LINE};border-radius:14px;border-collapse:separate;margin:0 0 16px"><tr>'
            f'<td style="padding:20px 20px 12px">{head}{TABLE} style="margin-top:16px">{rows}</table></td></tr></table>')


def _facts(lines: list[str]) -> str | None:
    got = [_FACT.match(x) for x in lines]
    if not all(got):
        return None
    if len(got) == 1:
        return _p(f"<b>{escape(got[0][1])}:</b> {_inline(got[0][2])}")
    rows = _rows([(escape(m[1]), _inline(m[2])) for m in got], 104, f"font-size:14px;line-height:1.6;color:{MUTED};")
    return f'{TABLE} style="margin:0 0 12px">{rows}</table>'


def _text(lines: list[str]) -> str:
    """Абзац; строки с тире становятся списком."""
    out, para, items = [], [], []

    def flush() -> None:
        if para:
            out.append(_p("<br>".join(para)))
        if items:
            li = "".join(f'<li style="margin:0 0 6px">{x}</li>' for x in items)
            out.append(f'<ul style="margin:0 0 16px;padding:0 0 0 22px;{F}font-size:16px;line-height:1.6;color:{NAVY}">{li}</ul>')
        para.clear()
        items.clear()

    for x in lines:
        if m := _BULLET.match(x):
            if para:
                flush()
            items.append(_inline(m[1]))
        else:
            if items:
                flush()
            para.append(_inline(x))
    flush()
    return "".join(out)


def html(kind: str, lang: str, subject: str, body: str, signature: str) -> str:
    blocks = [[x.strip() for x in b.splitlines() if x.strip()] for b in re.split(r"\n\s*\n", body.strip())]
    blocks = [b for b in blocks if b]
    parts, pre = [], ""
    for i, b in enumerate(blocks):
        made = None
        if kind == "code":
            if i == 0 and (made := _code(b[0])):
                pre = b[0]
                made += _text(b[1:])
            elif i == len(blocks) - 1:
                made = _p("<br>".join(map(_inline, b)), 14, MUTED)
        elif kind == "proposal":
            if made := _card(b):
                pre = pre or b[0]
            else:
                made = _facts(b)
        parts.append(made or _text(b))
    framed = kind in ("code", "proposal")
    who, _, note = signature.strip(" \n—").partition(". ")
    sign = _p(escape(who) + (f"<br>{escape(note)}" if note else ""), 13, MUTED, 0)
    logo = (f'<tr><td style="padding:28px 32px 0"><img src="cid:{LOGO_CID}" width="88" alt="Blue White" '
            f'style="display:block;border:0;width:88px;height:auto;{F}font-size:18px;color:{BLUE}"></td></tr>') if framed else ""
    bg, pad = ("#F5F9FC", "24px 32px 28px") if framed else ("#FFFFFF", "24px 24px 20px")
    box = f"border:1px solid {LINE};border-radius:14px;" if framed else ""
    hidden = (f'<div style="display:none;max-height:0;overflow:hidden">{escape(plain(pre))}</div>' if pre else "")
    return f"""<!DOCTYPE html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>{escape(subject)}</title></head>
<body style="margin:0;padding:0;background:{bg}">{hidden}
{TABLE} bgcolor="{bg}" style="background-color:{bg}"><tr><td align="{'center' if framed else 'left'}" style="padding:{'24px 12px' if framed else '0'}">
{TABLE} bgcolor="#FFFFFF" style="max-width:600px;background-color:#FFFFFF;border-collapse:separate;{box}">
{logo}
<tr><td style="padding:{pad}">{''.join(parts)}
{TABLE} style="margin-top:8px"><tr><td style="border-top:1px solid {LINE};padding-top:16px">{sign}</td></tr></table>
</td></tr></table>
</td></tr></table>
</body></html>
"""
