"""Обход сайта (с кэшем в data/kb_raw) + docs/faq_curated.md -> куски -> эмбеддинги -> pgvector.
Запуск: uv run python scripts/kb_ingest.py [--no-crawl]"""

import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))  # чтобы работал запуск из корня проекта


import sys

from app import kb
from app.kb_crawl import RAW, crawl
from app.settings import ROOT

if "--no-crawl" not in sys.argv:
    crawl()
pages = kb.load_pages(RAW, ROOT / "docs" / "faq_curated.md")
print(f"pages: {len(pages)}; chunks loaded: {kb.ingest(pages)}")
