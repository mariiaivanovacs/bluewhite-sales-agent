"""Документы агентства из kb/bluewhite -> раздел Documents в панели. Запуск: uv run python scripts/kb_load_docs.py

Уже загруженное не трогает: если менеджер заменил документ через панель, его версия остаётся. --replace загружает заново."""

import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import kb_docs, seller
from app.kb_formats import KbDenied

FOLDER = Path(__file__).resolve().parents[1] / "kb" / "bluewhite"


def load(replace: bool = False, embedder=None) -> int:
    have, added = {d["source"] for d in kb_docs.listing()["documents"]}, 0
    for path in sorted(p for p in FOLDER.iterdir() if not p.name.startswith(".")):
        name = unicodedata.normalize("NFC", path.name)   # macOS отдаёт «й» двумя знаками
        if name in have and not replace:
            print(f"уже есть: {name}")
            continue
        try:
            d = kb_docs.add_file(name, path.read_bytes(), embedder)
        except KbDenied as e:
            print(f"пропущен: {name}: {e}")
            continue
        added += 1
        print(f"загружен: {name}, кусков {d['chunks']}")
    return added


if __name__ == "__main__":
    if seller.conf():
        sys.exit("Это документы агентства, а не продавца автоматизаций: SELLER должен быть пустым.")
    print("загружено:", load("--replace" in sys.argv))
