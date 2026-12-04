"""Мелкие общие функции: размеры, длительность, время."""

from __future__ import annotations

import time
from datetime import UTC, datetime

UNITS = ("Б", "КБ", "МБ", "ГБ", "ТБ")


def format_size(size: int) -> str:
    """Размер в байтах в виде «12,3 МБ»."""
    value = float(max(size, 0))
    index = 0
    while value >= 1024 and index < len(UNITS) - 1:
        value /= 1024
        index += 1
    if index == 0:
        return f"{int(value)} {UNITS[0]}"
    text = f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{text.replace('.', ',')} {UNITS[index]}"


def format_duration(seconds: float | None) -> str:
    """Длительность в виде «3,2 с» или «1 мин 05 с»."""
    if seconds is None or seconds < 0:
        return "—"
    if seconds < 60:
        text = f"{seconds:.1f}".rstrip("0").rstrip(".")
        return f"{text.replace('.', ',')} с"
    minutes, rest = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes} мин {rest:02d} с"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes:02d} мин"


def iso_time(timestamp: float | None) -> str:
    """Unix-время в ISO 8601 (UTC)."""
    if not timestamp:
        return ""
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


def now() -> float:
    return time.time()
