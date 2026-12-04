"""Безопасная работа с внутренними ссылками (защита от open redirect)."""

from __future__ import annotations

from urllib.parse import urlparse


def safe_next(value: str | None, default: str = "/account") -> str:
    """Принимает только локальные пути (``/...``) без схемы и хоста."""
    if not value:
        return default
    value = value.strip()
    if not value.startswith("/") or value.startswith("//") or value.startswith("/\\"):
        return default
    if any(ch in value for ch in ("\\", "\n", "\r", "\t")):
        return default
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return default
    return value
