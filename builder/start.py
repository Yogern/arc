#!/usr/bin/env python3
"""Точка входа ARC Builder для хостинга.

Команда запуска в панели: ``python start.py``

Устанавливать нечего: сборщик использует только стандартную библиотеку
Python 3.11 или новее. Скрипт читает настройки из ``.env`` рядом с собой и
переменных окружения панели, поднимает HTTP-сервер и фоновый обработчик
заданий в одном процессе.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.version_info < (3, 11):  # noqa: UP036 — понятное сообщение вместо ошибки импорта
    print(
        f"[builder] ОШИБКА: нужен Python 3.11 или новее, а запущен {sys.version.split()[0]}",
        file=sys.stderr,
        flush=True,
    )
    raise SystemExit(1)

from arcbuilder.app import main  # noqa: E402 — путь к пакету подготавливается выше

if __name__ == "__main__":
    raise SystemExit(main(ROOT))
