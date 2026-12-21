"""База знаний от менеджера: файл или ссылка -> текст -> куски в поиске. Случаи 16-24 в docs/panel_roles.md."""

import hashlib
import io
import ipaddress
import re
import socket
import zipfile
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import httpx
from pypdf import PdfReader
from sqlalchemy import delete, func, select

from app import guards, kb
from app.db import session
from app.embeddings import Embedder, get_embedder
from app.models import KbChunk, KbDocument
from app.trace import span

MAX_BYTES, MAX_CHARS, MAX_PAGES = 10_000_000, 300_000, 300
FORMATS = ("pdf", "docx", "md", "txt")
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class KbDenied(Exception):
    """Документ не принят; текст ошибки показываем менеджеру."""


# ---------------------------------------------------------------- файл -> текст

def _pdf(data: bytes) -> str:
    try:
        r = PdfReader(io.BytesIO(data))
        if r.is_encrypted:
            raise KbDenied("This PDF is password-protected. Save it without a password and try again.")
        if len(r.pages) > MAX_PAGES:
            raise KbDenied(f"This PDF has more than {MAX_PAGES} pages. Split it and upload the parts.")
        text = "\n".join(p.extract_text() or "" for p in r.pages)
    except KbDenied:
        raise
    except Exception as e:  # битый файл: библиотека бросает разные ошибки
        raise KbDenied("Could not read this PDF. The file may be damaged.") from e
    if not text.strip():
        raise KbDenied("There is no text in this PDF, it looks like a scan. Upload a version with real text.")
    return text


def _docx(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if z.getinfo("word/document.xml").file_size > 5 * MAX_BYTES:
                raise KbDenied("This document is too large.")
            root = ElementTree.fromstring(z.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as e:
        raise KbDenied("Could not read this DOCX. The file may be damaged.") from e
    return "\n".join("".join(t.text or "" for t in p.iter(f"{_W}t")) for p in root.iter(f"{_W}p"))


def _plain(data: bytes) -> str:
    if b"\x00" in data:
        raise KbDenied("This is not a text file.")
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise KbDenied("Could not read this text file. Save it as UTF-8 and try again.")


def to_text(fmt: str, data: bytes) -> str:
    if len(data) > MAX_BYTES:
        raise KbDenied("The file is larger than 10 MB.")
    return {"pdf": _pdf, "docx": _docx}.get(fmt, _plain)(data)


# ---------------------------------------------------------------- ссылка -> текст

def _public(host: str | None) -> None:
    """Сервер не должен по просьбе из панели ходить на собственные внутренние адреса."""
    try:
        ips = {a[4][0] for a in socket.getaddrinfo(host, None)} if host else set()
    except OSError as e:
        raise KbDenied("This address was not found.") from e
    if not ips or any(not ipaddress.ip_address(ip.split("%")[0]).is_global for ip in ips):
        raise KbDenied("Only public websites can be added.")


def fetch(url: str) -> tuple[str, bytes]:
    """Вернуть (формат, содержимое). Каждое перенаправление проверяем заново."""
    with httpx.Client(timeout=15, follow_redirects=False,
                      headers={"User-Agent": "BlueWhiteDemoBot/0.1 (adds one page on request)"}) as c:
        for _ in range(4):
            u = urlsplit(url)
            if u.scheme not in ("http", "https"):
                raise KbDenied("The link must start with http:// or https://.")
            _public(u.hostname)
            try:
                with c.stream("GET", url) as r:
                    net = r.extensions.get("network_stream")
                    peer = net.get_extra_info("server_addr") if net else None
                    if peer and not ipaddress.ip_address(peer[0].split("%")[0]).is_global:
                        raise KbDenied("Only public websites can be added.")
                    if r.is_redirect:
                        url = urljoin(url, r.headers.get("location", ""))
                        continue
                    if r.status_code != 200:
                        raise KbDenied(f"The website answered with error {r.status_code}.")
                    ctype = r.headers.get("content-type", "").lower()
                    fmt = "pdf" if "pdf" in ctype else "html" if "html" in ctype else "txt" if "text/" in ctype else None
                    if not fmt:
                        raise KbDenied("This link is not a web page, text or PDF.")
                    data = b""
                    for part in r.iter_bytes():
                        data += part
                        if len(data) > MAX_BYTES:
                            raise KbDenied("The page is larger than 10 MB.")
                    return fmt, data
            except httpx.HTTPError as e:
                raise KbDenied("Could not open this link.") from e
    raise KbDenied("Too many redirects.")


def _html(data: bytes, url: str) -> tuple[str, str]:
    from bs4 import BeautifulSoup

    from app.kb_crawl import extract
    soup = BeautifulSoup(data, "html.parser")
    if not soup.body:
        raise KbDenied("There is no text on this page.")
    page = extract(str(soup), url)
    return page["title"] or url, page["text"]


# ---------------------------------------------------------------- в базу

def _clean(text: str) -> tuple[str, int]:
    """Строки, похожие на команды агенту, в базу не попадают."""
    lines = [" ".join(ln.split()) for ln in guards.normalize(text.replace("\x00", "")).split("\n")]
    lines = [ln for ln in lines if ln]
    good = [ln for ln in lines if not guards.looks_like_injection(ln)]
    # команда, разбитая на две строки: проверяем и соседние пары
    bad = {i for i in range(len(good) - 1) if guards.looks_like_injection(good[i] + " " + good[i + 1])}
    good = [ln for i, ln in enumerate(good) if i not in bad and i - 1 not in bad]
    return "\n".join(good), len(lines) - len(good)


def add(source: str, title: str, fmt: str, text: str, embedder: Embedder | None = None) -> dict:
    text, dropped = _clean(text)
    if len(text) > MAX_CHARS:
        raise KbDenied("The document is too long (over 300,000 characters). Split it and upload the parts.")
    lang = guards.detect_lang(text[:3000])
    url = source if fmt == "html" or source.startswith("http") else ""
    chunks = list({c["content_hash"]: c for c in kb.chunk_page(
        {"url": url, "lang": lang, "kind": "doc", "title": title, "text": text})}.values())
    if not chunks:
        raise KbDenied("There is almost no text here, nothing to add.")
    digest = hashlib.sha256(text.encode()).hexdigest()
    with session() as db:
        same = db.scalar(select(KbDocument).where(KbDocument.content_hash == digest))
        if same:
            raise KbDenied(f"This is already in the knowledge base: “{same.title}”.")
    vecs = (embedder or get_embedder()).embed([c["text"] for c in chunks])  # до записи: сбой не оставит половину
    with span("kb", "document_add", source=source[:200], chunks=len(chunks), dropped=dropped), session() as db:
        replaced = db.execute(delete(KbDocument).where(KbDocument.source == source)).rowcount
        doc = KbDocument(source=source, title=title, format=fmt, lang=lang, content_hash=digest,
                         dropped_lines=dropped)
        db.add(doc)
        db.flush()
        db.add_all(KbChunk(namespace=kb.DOCS, document_id=doc.id, embedding=v, **c)
                   for c, v in zip(chunks, vecs, strict=True))
        return {"id": doc.id, "title": title, "chunks": len(chunks), "dropped_lines": dropped,
                "replaced": bool(replaced), "has_prices": guards.mask_prices(text) != text}


def add_file(name: str, data: bytes, embedder: Embedder | None = None) -> dict:
    name = re.split(r"[\\/]", guards.normalize(name))[-1].strip()[:300]
    fmt = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if fmt not in FORMATS:
        raise KbDenied("Supported files: PDF, DOCX, MD, TXT.")
    if not data:
        raise KbDenied("The file is empty.")
    return add(name, name.rsplit(".", 1)[0] or name, fmt, to_text(fmt, data), embedder)


def add_url(url: str, embedder: Embedder | None = None) -> dict:
    url = url.strip().split("#")[0]
    fmt, data = fetch(url)
    title, text = _html(data, url) if fmt == "html" else (url.rstrip("/").rsplit("/", 1)[-1] or url, to_text(fmt, data))
    return add(url[:500], title[:300], fmt, text, embedder)


def listing() -> dict:
    with session() as db:
        n = dict(db.execute(select(KbChunk.document_id, func.count()).where(KbChunk.document_id.is_not(None))
                            .group_by(KbChunk.document_id)).all())
        priced = {d for d, t in db.execute(select(KbChunk.document_id, KbChunk.text)
                                           .where(KbChunk.document_id.is_not(None))) if guards.mask_prices(t) != t}
        docs = [{"id": d.id, "title": d.title, "source": d.source, "format": d.format, "lang": d.lang,
                 "verified": d.verified, "dropped_lines": d.dropped_lines, "chunks": n.get(d.id, 0),
                 "has_prices": d.id in priced, "created_at": d.created_at.isoformat()}
                for d in db.scalars(select(KbDocument).order_by(KbDocument.id.desc()))]
        pages, chunks, at = db.execute(select(func.count(func.distinct(KbChunk.url)), func.count(),
                                              func.max(KbChunk.created_at))
                                       .where(KbChunk.namespace == kb.NAMESPACE)).one()
    return {"documents": docs, "site": {"pages": pages, "chunks": chunks, "at": at.isoformat() if at else None}}


def chunks_of(doc_id: int) -> list[str]:
    with session() as db:
        if not db.get(KbDocument, doc_id):
            raise KbDenied("This document no longer exists.")
        return list(db.scalars(select(KbChunk.text).where(KbChunk.document_id == doc_id)
                               .order_by(KbChunk.chunk_index)))


def set_verified(doc_id: int, verified: bool) -> None:
    with span("kb", "document_verified", document=doc_id, verified=verified), session() as db:
        doc = db.get(KbDocument, doc_id)
        if not doc:
            raise KbDenied("This document no longer exists.")
        doc.verified = verified


def remove(doc_id: int) -> None:
    with span("kb", "document_delete", document=doc_id), session() as db:
        if not db.execute(delete(KbDocument).where(KbDocument.id == doc_id)).rowcount:
            raise KbDenied("This document no longer exists.")
