"""Сетевые утилиты: клиентский IP и определение HTTPS.

Заголовки ``X-Forwarded-*`` учитываются только если запрос пришёл от явно
настроенного доверенного прокси (``TRUSTED_PROXIES``).
"""

from __future__ import annotations

import ipaddress

from starlette.requests import Request

from arc.config import Settings


def _in_networks(address: str, networks) -> bool:  # type: ignore[no-untyped-def]
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in network for network in networks)


def is_trusted_peer(request: Request, settings: Settings) -> bool:
    if not settings.trusted_proxy_networks:
        return False
    peer = request.client.host if request.client else ""
    return _in_networks(peer, settings.trusted_proxy_networks)


def client_ip(request: Request, settings: Settings) -> str:
    peer = request.client.host if request.client else "unknown"
    if not is_trusted_peer(request, settings):
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    candidates = [item.strip() for item in forwarded.split(",") if item.strip()]
    for candidate in reversed(candidates):
        if not _in_networks(candidate, settings.trusted_proxy_networks):
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                continue
            return candidate
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        try:
            ipaddress.ip_address(real_ip)
        except ValueError:
            pass
        else:
            return real_ip
    return peer


def is_secure_request(request: Request, settings: Settings) -> bool:
    if request.url.scheme == "https":
        return True
    if is_trusted_peer(request, settings):
        return request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
    return False


def user_agent(request: Request) -> str:
    return request.headers.get("user-agent", "")[:200]
