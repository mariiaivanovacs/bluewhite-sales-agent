"""Запросы на адрес, который назвал посторонний человек: только публичные сайты, никогда внутренняя сеть сервера."""

import ipaddress
import socket


class NotPublic(Exception):
    """Адрес ведёт во внутреннюю сеть."""


class NotFound(Exception):
    """Такого адреса нет."""


def _public(ip: str) -> bool:
    a = ipaddress.ip_address(ip.split("%")[0])
    a = getattr(a, "ipv4_mapped", None) or a
    return a.is_global and not a.is_multicast


def check_host(host: str | None) -> None:
    try:
        ips = {a[4][0] for a in socket.getaddrinfo(host, None)} if host else set()
    except (OSError, UnicodeError) as e:
        raise NotFound(f"cannot resolve {host}") from e
    if not ips or not all(_public(ip) for ip in ips):
        raise NotPublic(host)


def _after_connect(event: str, info: dict) -> None:
    """Имя могло смениться между проверкой и запросом (DNS rebinding), поэтому смотрим, куда соединились на самом
    деле. Это происходит до отправки запроса: внутренний сервис не получит ничего."""
    if event == "connection.connect_tcp.complete":
        peer = info["return_value"].get_extra_info("server_addr")
        if not peer or not _public(peer[0]):
            raise NotPublic(str(peer))


GUARD = {"trace": _after_connect}
