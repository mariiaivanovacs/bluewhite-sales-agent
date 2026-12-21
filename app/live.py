"""Живые обновления панели и виджета (docs/live.md).

База сообщает «у лида N что-то изменилось» (триггеры, миграция 0009), поэтому неважно, какой процесс
записал сообщение: сайт, бот или почта. В сокет уходит только сигнал; сами данные браузер берёт
обычным запросом, где проверяются права."""

import asyncio
import contextlib
import json
import logging
import re
import time
from urllib.parse import urlsplit

import psycopg
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool

from app import auth, identity
from app.db import session
from app.settings import get_settings

log = logging.getLogger("live")
router = APIRouter()
SID = re.compile(r"[A-Za-z0-9_-]{16,64}")
MAX_ALL, MAX_IP = 500, 40
RECHECK_S = 60     # как часто перепроверяем вход: истёкшая кука не должна получать сигналы дальше
GATHER_S = 0.15    # ход агента пишет в базу много раз подряд: собираем в один сигнал


class Client:
    def __init__(self, ws: WebSocket, panel: bool, ip: str | None) -> None:
        self.ws, self.panel, self.ip = ws, panel, ip
        self.role, self.sid, self.lead = "guest", None, None
        self.pending: set[str] = set()
        self.wake = asyncio.Event()

    def wants(self, signal: str) -> bool:
        if signal in ("resync", "auth", "ready"):
            return True
        if signal.isdigit():
            return (self.panel and self.role != "guest") or int(signal) == self.lead
        return self.panel and (self.role != "guest" or signal == "state")

    def push(self, signal: str) -> None:
        if self.wants(signal):
            self.pending.add(signal)
            self.wake.set()

    async def pump(self) -> None:
        while True:
            await self.wake.wait()
            await asyncio.sleep(GATHER_S)
            self.wake.clear()
            got, self.pending = self.pending, set()
            if self.panel:
                out = {"leads": sorted(int(s) for s in got if s.isdigit()),
                       "about": sorted(s for s in got if not s.isdigit())}
            else:
                out = {"changed": True}  # виджету номер лида знать незачем
            await self.ws.send_text(json.dumps(out))

    def look(self) -> bool:
        """Кто это сейчас. Возвращает True, если роль изменилась."""
        was = self.role
        self.role = auth.role_of(self.ws) if self.panel else "guest"
        if self.sid:
            with session() as db:
                own = identity.find_lead(db, "web", self.sid)
                self.lead = own.id if own else None
        return was != self.role


clients: set[Client] = set()


def broadcast(signal: str) -> None:
    for c in clients:
        c.push(signal)


async def listen() -> None:
    """Одно соединение с базой на процесс. Оборвалось: подключаемся снова и просим всех перечитать данные."""
    wait = 1
    while True:
        try:
            url = get_settings().database_url.replace("+psycopg", "")
            async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
                await conn.execute("LISTEN bw_live")
                broadcast("resync")
                wait = 1
                async for n in conn.notifies():
                    broadcast(n.payload)
        except psycopg.Error as e:
            log.warning("live: database connection lost, retry in %s s: %s", wait, e)
        await asyncio.sleep(wait)
        wait = min(wait * 2, 30)


@contextlib.asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(listen())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _same_origin(ws: WebSocket) -> bool:
    """Браузер не ограничивает сокеты с чужих сайтов, поэтому проверяем сами."""
    return urlsplit(ws.headers.get("origin") or "").netloc == ws.headers.get("host")


def _sid(raw: str) -> str | None:
    try:
        sid = json.loads(raw).get("sid") if len(raw) < 300 else None
    except (ValueError, AttributeError):
        return None
    return sid if isinstance(sid, str) and SID.fullmatch(sid) else None


async def _serve(ws: WebSocket, panel: bool) -> None:
    ip = auth.client_ip(ws)
    if (panel and not _same_origin(ws)) or len(clients) >= MAX_ALL or sum(c.ip == ip for c in clients) >= MAX_IP:
        await ws.close(1008)
        return
    await ws.accept()
    c = Client(ws, panel, ip)
    clients.add(c)
    pump = asyncio.create_task(c.pump())
    try:
        c.sid = _sid(await asyncio.wait_for(ws.receive_text(), 10))
        await run_in_threadpool(c.look)
        c.push("ready")
        while True:
            t0 = time.monotonic()
            try:
                c.sid = _sid(await asyncio.wait_for(ws.receive_text(), RECHECK_S)) or c.sid
            except TimeoutError:
                pass
            if await run_in_threadpool(c.look):
                c.push("auth")
            await asyncio.sleep(max(0, 0.5 - (time.monotonic() - t0)))  # частые сообщения не грузят базу
    except (WebSocketDisconnect, TimeoutError, RuntimeError, KeyError):
        pass  # закрыли вкладку, пропала сеть или клиент молчит
    finally:
        clients.discard(c)
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pump
        with contextlib.suppress(Exception):
            await ws.close()


@router.websocket("/api/admin/live")
async def panel_live(ws: WebSocket):
    await _serve(ws, panel=True)


@router.websocket("/api/live")
async def widget_live(ws: WebSocket):
    """Виджет стоит на чужом сайте, поэтому Origin не проверяем: доступ даёт секретный номер разговора."""
    await _serve(ws, panel=False)
