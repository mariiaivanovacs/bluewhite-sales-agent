"""Карточки kb/automation/cards.yaml -> поиск. Запуск: SELLER=automation uv run python scripts/kb_ingest_automation.py"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import kb, seller

if not seller.conf():
    sys.exit("SELLER=automation is not set")
pages = seller.pages()
print(f"cards: {len(pages)}; chunks loaded: {kb.ingest(pages)}")
