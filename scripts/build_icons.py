#!/usr/bin/env python3
"""Собирает SVG-спрайт из иконок Lucide (ISC) для интерфейса ARC.

Использование:
    python scripts/build_icons.py /path/to/lucide-<version>/icons

Архив исходников: https://github.com/lucide-icons/lucide (codeload.github.com).
В репозитории ARC хранится только готовый спрайт и список нужных иконок.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ICONS = """
activity archive archive-restore arrow-left arrow-right arrow-up-down badge-check ban bell
book-open box boxes building-2 calendar calendar-clock check check-check chevron-down chevron-left
chevron-right chevrons-up-down circle-alert circle-check circle-dot circle-help circle-x
clock cloud cloud-off cloud-upload code copy cpu database database-backup download ellipsis external-link
eye eye-off file file-archive file-check file-code file-text file-warning filter fingerprint flag folder
folder-open folder-tree gauge globe grid-2x2 hammer hard-drive hard-drive-download history house image info key
key-round languages layers layout-grid life-buoy link list list-checks list-tree loader lock lock-keyhole
log-in log-out mail menu minus monitor monitor-check monitor-x moon network package palette panels-top-left
pencil play plug plug-zap plus power qr-code refresh-cw rocket rotate-ccw rows-3 save scale scan search
send server server-cog settings settings-2 shield shield-alert shield-check shield-off shield-question
signature sliders-horizontal smartphone square-pen star sun sun-moon tag terminal timer trash-2 triangle-alert
type undo-2 upload user user-check user-cog user-plus user-x users users-round wifi wifi-off wrench x
"""

SVG_ATTRS = (
    'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"'
)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    source = Path(sys.argv[1])
    names = sorted(set(ICONS.split()))
    symbols: list[str] = []
    missing: list[str] = []
    for name in names:
        path = source / f"{name}.svg"
        if not path.exists():
            missing.append(name)
            continue
        text = path.read_text("utf-8")
        inner = re.sub(r"^.*?<svg[^>]*>", "", text, count=1, flags=re.S)
        inner = re.sub(r"</svg>\s*$", "", inner, count=1, flags=re.S).strip()
        inner = re.sub(r"\s+", " ", inner)
        symbols.append(f'  <symbol id="{name}" viewBox="0 0 24 24" {SVG_ATTRS}>{inner}</symbol>')

    out = Path(__file__).resolve().parents[1] / "arc" / "static" / "icons" / "lucide.svg"
    out.parent.mkdir(parents=True, exist_ok=True)
    header = "<!-- Иконки Lucide (ISC). Сгенерировано scripts/build_icons.py, не редактировать вручную. -->\n"
    out.write_text(
        header
        + '<svg xmlns="http://www.w3.org/2000/svg" style="display:none">\n'
        + "\n".join(symbols)
        + "\n</svg>\n",
        "utf-8",
    )
    print(f"Записано {len(symbols)} иконок в {out}")
    if missing:
        print("Не найдены:", ", ".join(missing))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
