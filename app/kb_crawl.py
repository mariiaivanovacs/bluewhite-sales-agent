"""Обход публичного сайта агентства: только /ru/ и /en/ из sitemap, robots.txt соблюдаем,
пауза между запросами. Сырые страницы кладём в data/kb_raw/, чтобы не ходить на сайт повторно."""

import hashlib
import json
import re
import time
import urllib.robotparser
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from app.settings import ROOT

SITE = "https://bluewhiteagency.com"
UA = "BlueWhiteDemoBot/0.1 (demo for Blue White Agency; one-off read of public pages)"
RAW = ROOT / "data" / "kb_raw"
SKIP = re.compile(r"/(cookie-policy|privacy-policy|wp-admin|tag|author|feed|portfolio-types|404-page)/")
DROP_SELECTORS = ["script", "style", "noscript", "svg", "form", "nav", "header", "footer", "iframe",
                  ".elementor-location-popup", ".elementor-location-header", ".elementor-location-footer"]


def kind_of(url: str) -> str:
    if "/portfolio-item/" in url:
        return "case"
    path = url.removeprefix(SITE).strip("/").split("/")
    service_roots = {"b2b-lead-generation", "ai-search-optimization", "uslugi", "services", "web", "copywriting",
                     "cold-email-outreach-linkedin-outreach", "about", "about-us", "contact", "contacts"}
    if len(path) == 1 or path[1] in service_roots:
        return "service"
    return "blog"


def sitemap_urls(client: httpx.Client) -> list[str]:
    xml = client.get(f"{SITE}/sitemap.xml").text
    urls = re.findall(r"<loc><!\[CDATA\[(https://bluewhiteagency\.com/[^\]]+)\]\]></loc>", xml)
    return sorted({u for u in urls if re.match(rf"{SITE}/(ru|en)/", u) and "wp-content" not in u
                   and not SKIP.search(u)})


def extract(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    lang = "ru" if "/ru/" in url else "en"
    title = (soup.title.string or "").strip() if soup.title else ""
    main = soup.find("main") or soup.body
    for sel in DROP_SELECTORS:
        for el in main.select(sel):
            el.decompose()
    lines = []
    blocks = ["h1", "h2", "h3", "h4", "p", "li", "td", "th", "blockquote"]
    for el in main.find_all(blocks + ["span", "div"]):
        if el.find_parent(blocks):  # внутри уже взятого блока: текст попадёт вместе с ним
            continue
        if el.name in ("span", "div") and el.find(blocks + ["div"]):
            continue
        text = " ".join(el.get_text(" ", strip=True).split())
        if not text or (el.name in ("span", "div") and len(text) < 25 and not re.search(r"\d", text)):
            continue  # обрывки анимированных заголовков и подписи кнопок
        lines.append(("## " if el.name in ("h1", "h2", "h3") else "") + text)
    dedup, seen = [], set()
    for ln in lines:
        if ln not in seen:
            seen.add(ln)
            dedup.append(ln)
    return {"url": url, "lang": lang, "kind": kind_of(url), "title": title, "text": "\n".join(dedup)}


def crawl(delay: float = 1.0, limit: int | None = None) -> list[Path]:
    RAW.mkdir(parents=True, exist_ok=True)
    saved = []
    with httpx.Client(headers={"User-Agent": UA}, timeout=30, follow_redirects=True) as client:
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(client.get(f"{SITE}/robots.txt").text.splitlines())
        urls = sitemap_urls(client)[:limit]
        for i, url in enumerate(urls, 1):
            out = RAW / (hashlib.sha1(url.encode()).hexdigest()[:16] + ".json")
            if out.exists():
                saved.append(out)
                continue
            if not rp.can_fetch(UA, url):
                print(f"skip (robots) {url}")
                continue
            r = client.get(url)
            if r.status_code != 200:
                print(f"{r.status_code} {url}")
                continue
            (RAW / "html").mkdir(exist_ok=True)
            (RAW / "html" / (out.stem + ".html")).write_text(r.text)
            out.write_text(json.dumps({"url": url, **extract(r.text, url)}, ensure_ascii=False))
            saved.append(out)
            print(f"[{i}/{len(urls)}] {url}")
            time.sleep(delay)
    return saved


if __name__ == "__main__":
    crawl()
