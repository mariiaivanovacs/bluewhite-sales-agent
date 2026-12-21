"""Вход в панель: гость, менеджер, админ (docs/panel_roles.md).

Роль лежит в подписанной куке. Смена пароля сразу отменяет все старые входы.
Пароли не заданы: на локальном адресе панель открыта, на публичном все остаются гостями."""

import hashlib
import hmac
import secrets
import time
from datetime import timedelta
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response

from app import control
from app.ratelimit import count, hit
from app.settings import get_settings

COOKIE, TTL = "bw_panel", 12 * 3600
LEVEL = {"guest": 0, "manager": 1, "admin": 2}
LOGIN_LIMIT, LOGIN_WINDOW = 10, timedelta(minutes=15)


def client_ip(req: Request) -> str | None:
    # за Caddy реальный адрес в X-Forwarded-For; доверяем заголовку только от локального прокси
    host = req.client.host if req.client else None
    if host in ("127.0.0.1", "::1") or (host or "").startswith("172."):
        fwd = req.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return host


def open_mode() -> bool:
    st = get_settings()
    return (not st.admin_password and not st.manager_password
            and urlsplit(st.public_base_url).hostname in ("127.0.0.1", "localhost", "::1"))


def _sign(payload: str) -> str:
    st = get_settings()
    key = f"{control.panel_secret()}\n{st.admin_password}\n{st.manager_password}"
    return hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()


def role_of(req: Request) -> str:
    role, _, rest = (req.cookies.get(COOKIE) or "").partition(".")
    exp, _, sig = rest.partition(".")
    if (role in LEVEL and exp.isdigit() and int(exp) > time.time()
            and hmac.compare_digest(sig.encode(), _sign(f"{role}.{exp}").encode())):
        return role
    return "admin" if open_mode() else "guest"


def login(req: Request, resp: Response, password: str, role: str | None = None) -> str:
    """role без пароля работает только в открытом локальном режиме (посмотреть панель глазами роли)."""
    st = get_settings()
    if open_mode():
        got = role if role in LEVEL else "admin"
    else:
        key = f"login:{client_ip(req)}"
        if count(key, LOGIN_WINDOW) >= LOGIN_LIMIT:
            raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
        got = next((r for r, pw in (("admin", st.admin_password), ("manager", st.manager_password))
                    if pw and secrets.compare_digest(password.encode(), pw.encode())), None)
        if not got:
            hit(key, LOGIN_LIMIT, LOGIN_WINDOW)
            raise HTTPException(401, "Wrong password.")
    payload = f"{got}.{int(time.time()) + TTL}"
    resp.set_cookie(COOKIE, f"{payload}.{_sign(payload)}", max_age=TTL, httponly=True, samesite="strict",
                    secure=st.public_base_url.startswith("https"))
    return got


def panel_request(req: Request) -> None:
    """Изменения принимаем только от самой панели: чужой сайт этот заголовок поставить не может."""
    if req.method not in ("GET", "HEAD") and req.headers.get("x-bw-panel") != "1":
        raise HTTPException(403, "Not a panel request.")


def _need(level: str):
    def check(req: Request) -> str:
        role = role_of(req)
        if LEVEL[role] < LEVEL[level]:
            raise HTTPException(401 if role == "guest" else 403,
                                "Sign in as a manager." if role == "guest" else "Only an admin can do this.")
        return role
    return check


require_manager = _need("manager")
require_admin = _need("admin")
