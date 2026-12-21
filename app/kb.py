"""База знаний: нарезка, загрузка в pgvector, поиск с порогом.
Агент называет цены и обещания только из найденных кусков; ниже порога ответ пустой,
и агент передаёт вопрос менеджеру."""

import hashlib
import json
from pathlib import Path

import tiktoken
from sqlalchemy import delete, or_, select

from app import guards, seller
from app.db import session
from app.embeddings import Embedder, get_embedder
from app.models import KbChunk, KbDocument
from app.trace import span

NAMESPACE = seller.conf().get("namespace", "bluewhite_public_site_v1")
DOCS = seller.conf().get("docs_namespace", "bluewhite_manager_docs_v1")  # документы менеджера (app/kb_docs.py): перезаливка сайта их не трогает
CHUNK_TOKENS, OVERLAP_TOKENS = 400, 60
CARD_KINDS = ("solution", "domain", "play", "integration", "price", "case", "process")
TOP_K = 5
THRESHOLD = 0.38  # подобран на живых вопросах: по теме от 0.40, не по теме до 0.34 (docs/kb_calibration.md)
FAQ_BOOST = 0.05  # проверенные вручную цены выше обычного текста страницы

_enc = tiktoken.get_encoding("cl100k_base")


def ntok(s: str) -> int:
    return len(_enc.encode(s))


def chunk_page(page: dict) -> list[dict]:
    """Режем по строкам до ~400 токенов, с перекрытием ~60 токенов хвостовыми строками.
    Слишком длинную строку режем по токенам."""
    lines: list[str] = []
    for ln in page["text"].split("\n"):
        ids = _enc.encode(ln)
        if len(ids) <= CHUNK_TOKENS:
            lines.append(ln)
        else:
            lines += [_enc.decode(ids[i:i + CHUNK_TOKENS]) for i in range(0, len(ids), CHUNK_TOKENS - OVERLAP_TOKENS)]
    if not page["url"] and page["kind"] in CARD_KINDS:  # карточку не режем: цена не отрывается от условий
        lines = ["\n".join(lines)]
    chunks, cur, cur_t = [], [], 0
    for ln in lines:
        t = ntok(ln) + 1
        if cur and cur_t + t > CHUNK_TOKENS:
            chunks.append(cur)
            tail, tail_t = [], 0
            for prev in reversed(cur):
                pt = ntok(prev) + 1
                if tail_t + pt > OVERLAP_TOKENS:
                    break
                tail.insert(0, prev)
                tail_t += pt
            cur, cur_t = tail, tail_t
        cur.append(ln)
        cur_t += t
    if cur:
        chunks.append(cur)
    head = "".join(f"{x}\n" for x in (page["title"], page["url"]) if x)
    out = []
    for i, c in enumerate(chunks):
        body = "\n".join(c).strip()
        if ntok(body) < 15:  # пустые хвосты страниц не нужны
            continue
        text = head + body
        out.append({"url": page["url"], "lang": page["lang"], "kind": page["kind"], "title": page["title"][:300],
                    "chunk_index": i, "text": text, "tokens": ntok(text),
                    "content_hash": hashlib.sha256(text.encode()).hexdigest()})
    return out


def load_pages(raw_dir: Path, faq_path: Path | None = None) -> list[dict]:
    pages = [json.loads(p.read_text()) for p in sorted(raw_dir.glob("*.json"))]
    if faq_path and faq_path.exists():
        pages += faq_pages(faq_path)
    return pages


def faq_pages(path: Path) -> list[dict]:
    """docs/faq_curated.md: блоки '## вопрос' + текст + строка 'Источник: URL'. Один блок = один кусок."""
    pages = []
    for block in path.read_text().split("\n## ")[1:]:
        title, _, body = block.partition("\n")
        src = next((ln.split(":", 1)[1].strip() for ln in body.splitlines() if ln.startswith("Источник:")), "")
        lang = "en" if "/en/" in src else "ru"
        pages.append({"url": src, "lang": lang, "kind": "faq", "title": title.strip(), "text": body.strip()})
    return pages


def ingest(pages: list[dict], embedder: Embedder | None = None, namespace: str = NAMESPACE) -> int:
    """Полная перезаливка пространства одной транзакцией: поиск не видит половину базы."""
    embedder = embedder or get_embedder()
    chunks, seen = [], set()
    for p in pages:
        for c in chunk_page(p):
            if c["content_hash"] not in seen:
                seen.add(c["content_hash"])
                chunks.append(c)
    vecs = embedder.embed([c["text"] for c in chunks])
    with span("kb", "ingest", namespace=namespace, chunks=len(chunks), pages=len(pages)), session() as db:
        db.execute(delete(KbChunk).where(KbChunk.namespace == namespace))
        db.add_all(KbChunk(namespace=namespace, embedding=v, **c) for c, v in zip(chunks, vecs, strict=True))
    return len(chunks)


def search(query: str, top_k: int = TOP_K, threshold: float = THRESHOLD, lang: str | None = None,
           embedder: Embedder | None = None, namespace: str = NAMESPACE) -> list[dict]:
    """Ближайшие куски по косинусу. Всё ниже порога отбрасываем: лучше «не знаю», чем выдумка."""
    embedder = embedder or get_embedder()
    qv = embedder.embed([query])[0]
    with span("kb", "search", query=query[:200]) as s, session() as db:
        dist = KbChunk.embedding.cosine_distance(qv)
        spaces = [NAMESPACE, DOCS] if namespace == NAMESPACE else [namespace]
        q = (select(KbChunk, (1 - dist).label("score"), KbDocument.verified)
             .outerjoin(KbDocument, KbDocument.id == KbChunk.document_id).where(KbChunk.namespace.in_(spaces)))
        if lang and not seller.conf():   # карточки автоматизаций есть только на русском, ответ на языке клиента
            # документы менеджера ищем на любом языке: перевода у них нет, агент ответит на языке лида
            q = q.where(or_(KbChunk.lang == lang, KbChunk.document_id.is_not(None)))
        rows = db.execute(q.order_by(dist).limit(top_k * 4)).all()
        # порог по чистой близости; приоритет FAQ только меняет порядок, а не пропускает мусор
        passed = [(c, float(score), verified) for c, score, verified in rows if score >= threshold]
        ranked = sorted(passed, key=lambda r: -(r[1] + (FAQ_BOOST if r[0].kind == "faq" else 0.0)))[:top_k]
        # цены из непроверенного документа агент не видит, значит и назвать не может
        hits = [{"text": guards.mask_prices(c.text) if verified is False else c.text, "url": c.url, "kind": c.kind, "lang": c.lang, "title": c.title,
                 "score": round(score, 4)} for c, score, verified in ranked]
        s.data.update(top_score=round(float(rows[0][1]), 4) if rows else None, hits=len(hits))
    return hits


CASE_FLOOR = 0.22  # по кейсам сходство ниже, чем по услугам (0.25-0.36): общий порог 0.38 прятал их все


def cases(query: str, lang: str | None = None, top: int = 3, embedder: Embedder | None = None,
          namespace: str = NAMESPACE) -> list[dict]:
    """Ближайшие кейсы, по одному лучшему куску на кейс. Насколько кейс подходит, решает и говорит агент."""
    qv = (embedder or get_embedder()).embed([query])[0]
    with span("kb", "cases", query=query[:200]) as s, session() as db:
        dist = KbChunk.embedding.cosine_distance(qv)
        q = select(KbChunk, (1 - dist)).where(KbChunk.namespace == namespace, KbChunk.kind == "case",
                                              KbChunk.url.contains("/portfolio-item/"))
        if lang:
            q = q.where(KbChunk.lang == lang)
        best: dict[str, dict] = {}
        for c, score in db.execute(q.order_by(dist).limit(top * 8)):
            if float(score) >= CASE_FLOOR and len(best) < top:
                best.setdefault(c.url, {"text": c.text, "url": c.url, "score": round(float(score), 4)})
        s.data["hits"] = len(best)
    return list(best.values())
