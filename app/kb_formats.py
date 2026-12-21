"""Файл любого поддерживаемого вида -> текст для базы знаний. Таблицы читаем построчно, чтобы цена не терялась без услуги."""

import csv
import datetime as dt
import io
import re
import zipfile
from collections.abc import Iterable
from xml.etree import ElementTree

from pypdf import PdfReader

MAX_BYTES, MAX_CHARS, MAX_PAGES = 10_000_000, 300_000, 300
FORMATS = ("pdf", "docx", "xlsx", "pptx", "odt", "ods", "odp", "rtf", "csv", "tsv", "html", "htm", "md", "txt")
SUPPORTED = "PDF, DOCX, XLSX, PPTX, ODT, ODS, ODP, RTF, CSV, TSV, HTML, MD, TXT"
_SAVE_AS = {"doc": "DOCX or PDF", "xls": "XLSX or CSV", "ppt": "PPTX or PDF", "pages": "DOCX or PDF",
            "numbers": "XLSX or CSV", "key": "PPTX or PDF"}
_IMAGES = ("png", "jpg", "jpeg", "webp", "heic", "gif", "tif", "tiff")
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_T = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_TB = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"


class KbDenied(Exception):
    """Документ не принят; текст ошибки показываем менеджеру."""


def refuse(fmt: str) -> KbDenied:
    """Что делать с файлом, который не читаем."""
    if fmt in _SAVE_AS:
        return KbDenied(f"The old {fmt.upper()} format is not supported. Save the file as {_SAVE_AS[fmt]} and try again.")
    if fmt in _IMAGES:
        return KbDenied("This is a picture, the agent reads only text. Upload a document with real text.")
    return KbDenied(f"Supported files: {SUPPORTED}.")


# ---------------------------------------------------------------- таблицы

def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d" if v.time() == dt.time() else "%Y-%m-%d %H:%M")
    if isinstance(v, float):
        return f"{v:.10g}"
    return " ".join(str(v).split())


def _table(rows: Iterable[Iterable]) -> list[str]:
    """Каждая строка сама себя объясняет: «Service: SEO audit; Price: 350 €». Без заголовка: «a | b»."""
    out, head, size = [], None, 0
    for raw in rows:
        row = [_cell(v) for v in raw]
        while row and not row[-1]:
            row.pop()
        if not any(row):
            head = None   # пустая строка отделяет следующую таблицу
            continue
        filled = [v for v in row if v]
        if head is None:
            is_head = len(filled) == len(row) >= 2 and not any(re.search(r"\d", v) for v in row)
            head = row if is_head else []
            if is_head:
                continue
        if head and len(filled) > 1:
            line = "; ".join(f"{head[i]}: {v}" if i < len(head) else v for i, v in enumerate(row) if v)
        else:
            line = " | ".join(filled)
        out.append(line)
        size += len(line) + 1
        if size > MAX_CHARS:
            raise KbDenied("The document is too long (over 300,000 characters). Split it and upload the parts.")
    return out


# ---------------------------------------------------------------- форматы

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


def _unzip(data: bytes, fmt: str) -> zipfile.ZipFile:
    """Офисный файл это архив. Архив-бомбу не распаковываем, файл с паролем называем своим именем."""
    if data[:4] == b"\xd0\xcf\x11\xe0":
        raise KbDenied("This file is password-protected or saved in an old format. Save it again without a password.")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise KbDenied(f"Could not read this {fmt.upper()}. The file may be damaged.") from e
    if sum(i.file_size for i in z.infolist() if i.filename.endswith((".xml", ".rels"))) > 5 * MAX_BYTES:
        raise KbDenied("This document is too large.")
    return z


def _docx(data: bytes) -> str:
    with _unzip(data, "docx") as z:
        root = ElementTree.fromstring(z.read("word/document.xml"))

    def para(p) -> str:
        return "".join(t.text or "" if t.tag == f"{_W}t" else " " for t in p.iter()
                       if t.tag in (f"{_W}t", f"{_W}tab", f"{_W}br"))

    def walk(node) -> list[str]:
        out = []
        for el in node:
            if el.tag == f"{_W}p":
                out.append(para(el))
            elif el.tag == f"{_W}tbl":
                out += _table([" ".join(para(p) for p in c.iter(f"{_W}p")) for c in tr.findall(f"{_W}tc")]
                              for tr in el.findall(f"{_W}tr"))
            else:  # содержимое полей и правок лежит глубже
                out += walk(el)
        return out
    return "\n".join(walk(root))


def _xlsx(data: bytes) -> str:
    from openpyxl import load_workbook
    _unzip(data, "xlsx").close()
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        out = []
        for ws in wb.worksheets:
            if ws.sheet_state != "visible":   # скрытый лист менеджер мог не заметить, клиенту его не цитируем
                continue
            lines = _table(ws.iter_rows(values_only=True))
            out += ([ws.title] if lines and len(wb.worksheets) > 1 else []) + lines
        return "\n".join(out)
    finally:
        wb.close()


def _pptx(data: bytes) -> str:
    out = []
    with _unzip(data, "pptx") as z:
        slides = sorted((int(m[1]), m[0]) for n in z.namelist() if (m := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", n)))
        for _, name in slides:
            root = ElementTree.fromstring(z.read(name))
            if root.get("show") == "0":
                continue
            in_table = {p for t in root.iter(f"{_A}tbl") for p in t.iter(f"{_A}p")}

            def para(p) -> str:
                return "".join(t.text or "" for t in p.iter(f"{_A}t"))
            out += [para(p) for p in root.iter(f"{_A}p") if p not in in_table]
            for t in root.iter(f"{_A}tbl"):
                out += _table([" ".join(para(p) for p in c.iter(f"{_A}p")) for c in tr.findall(f"{_A}tc")]
                              for tr in t.findall(f"{_A}tr"))
    return "\n".join(out)


def _odf(data: bytes) -> str:
    """ODT, ODS, ODP: одна и та же разметка."""
    with _unzip(data, "file") as z:
        root = ElementTree.fromstring(z.read("content.xml"))

    def para(p) -> str:
        return (p.text or "") + "".join((" " if c.tag in (f"{_T}s", f"{_T}tab", f"{_T}line-break") else para(c))
                                        + (c.tail or "") for c in p)

    def row(tr) -> list[str]:
        cells = []
        for c in tr.findall(f"{_TB}table-cell"):
            text = " ".join(para(p) for p in c.iter(f"{_T}p"))
            cells += [text] * (min(int(c.get(f"{_TB}number-columns-repeated", "1")), 50) if text else 1)
        return cells

    def walk(node) -> list[str]:
        out = []
        for el in node:
            if el.tag in (f"{_T}p", f"{_T}h"):
                out.append(para(el))
            elif el.tag == f"{_TB}table":
                out += _table(row(tr) for tr in el.iter(f"{_TB}table-row"))
            else:
                out += walk(el)
        return out
    return "\n".join(walk(root))


def _rtf(data: bytes) -> str:
    from striprtf.striprtf import rtf_to_text
    if not data.lstrip().startswith(b"{\\rtf"):
        raise KbDenied("Could not read this RTF. The file may be damaged.")
    return rtf_to_text(data.decode("latin-1"), errors="ignore")


def _plain(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):   # «Текст Юникод» из Excel и Блокнота
        return data.decode("utf-16", errors="replace")
    if b"\x00" in data:
        raise KbDenied("This is not a text file.")
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise KbDenied("Could not read this text file. Save it as UTF-8 and try again.")


def _csv(data: bytes) -> str:
    text = _plain(data)
    first = text.lstrip().split("\n", 1)[0]
    sep = max("\t;,|", key=first.count)
    return "\n".join(_table(csv.reader(io.StringIO(text), delimiter=sep)))


_READ = {"pdf": _pdf, "docx": _docx, "xlsx": _xlsx, "pptx": _pptx, "odt": _odf, "ods": _odf, "odp": _odf,
         "rtf": _rtf, "csv": _csv, "tsv": _csv}


def to_text(fmt: str, data: bytes) -> str:
    if len(data) > MAX_BYTES:
        raise KbDenied("The file is larger than 10 MB.")
    try:
        return _READ.get(fmt, _plain)(data)
    except KbDenied:
        raise
    except Exception as e:  # битый файл не должен ронять панель; причина менеджеру понятна
        raise KbDenied(f"Could not read this {fmt.upper()}. The file may be damaged.") from e
