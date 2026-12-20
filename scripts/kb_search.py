"""Поиск по базе знаний из консоли: uv run python scripts/kb_search.py "цена GEO" [--all]"""

import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))  # чтобы работал запуск из корня проекта


import sys

from app import kb

args = [a for a in sys.argv[1:] if not a.startswith("--")]
threshold = -1.0 if "--all" in sys.argv else kb.THRESHOLD
hits = kb.search(" ".join(args), threshold=threshold)
if not hits:
    print("ничего выше порога: агент скажет «уточню у менеджера»")
for h in hits:
    print(f"{h['score']:.3f}  [{h['kind']}/{h['lang']}] {h['url']}")
    print("   " + h["text"].split("\n", 2)[-1][:300].replace("\n", " | "))
