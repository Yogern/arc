#!/usr/bin/env python3
"""Создаёт значок клиента ARC: client/res/arc.ico и client/res/arc-64.rgba.

Значок — тот же логотип, что рисует интерфейс (скруглённый квадрат и буква «A»),
поэтому файл генерируется без сторонних библиотек: только геометрия и усреднение
пикселей. Запуск: python scripts/build_client_icon.py
"""

from __future__ import annotations

import math
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "client" / "res"

BASE = 256
SIZES = (16, 32, 48, 64, 128, 256)

ACCENT = (0x1F, 0x5F, 0xBF)
ACCENT_HOVER = (0x6E, 0xA8, 0xFF)
WHITE = (0xFF, 0xFF, 0xFF)


def rounded_rect_distance(x: float, y: float, half: float, radius: float) -> float:
    """Знаковое расстояние до скруглённого квадрата (отрицательное — внутри)."""
    qx = abs(x - 0.5) - (half - radius)
    qy = abs(y - 0.5) - (half - radius)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - radius


def distance_to_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def coverage(distance: float, size: int) -> float:
    """Сглаживание края шириной в один пиксель."""
    return max(0.0, min(1.0, 0.5 - distance * size))


def render(size: int) -> list[list[tuple[int, int, int, int]]]:
    """Отрисовка значка: скруглённый квадрат, рамка и буква «A»."""
    radius = 0.22
    inset = 0.06
    half = 0.0425
    rows: list[list[tuple[int, int, int, int]]] = []
    for py in range(size):
        row: list[tuple[int, int, int, int]] = []
        for px in range(size):
            x = (px + 0.5) / size
            y = (py + 0.5) / size
            background = coverage(rounded_rect_distance(x, y, 0.5, radius), size)
            if background <= 0.0:
                row.append((0, 0, 0, 0))
                continue
            # Рамка и заливка — непересекающиеся области: рамка снаружи, заливка внутри.
            inner = coverage(rounded_rect_distance(x, y, 0.5 - inset, max(radius - inset, 0.02)), size)
            band = max(0.0, background - inner)
            letter = (
                coverage(
                    min(
                        distance_to_segment(x, y, 0.28, 0.72, 0.50, 0.25),
                        distance_to_segment(x, y, 0.50, 0.25, 0.72, 0.72),
                        distance_to_segment(x, y, 0.36, 0.57, 0.64, 0.57),
                    )
                    - half,
                    size,
                )
                * background
            )
            channels = []
            for index in range(3):
                value = ACCENT[index] * inner + ACCENT_HOVER[index] * band
                value = value * (1.0 - letter) + WHITE[index] * letter
                channels.append(round(value / background))
            row.append((channels[0], channels[1], channels[2], round(background * 255)))
        rows.append(row)
    return rows


def area_weights(source: int, target: int) -> list[list[tuple[int, float]]]:
    """Веса исходных пикселей для каждого пикселя результата."""
    scale = source / target
    result: list[list[tuple[int, float]]] = []
    for index in range(target):
        start, end = index * scale, (index + 1) * scale
        items: list[tuple[int, float]] = []
        for pos in range(int(math.floor(start)), min(int(math.ceil(end)), source)):
            weight = min(end, pos + 1) - max(start, pos)
            if weight > 0:
                items.append((pos, weight))
        result.append(items)
    return result


def resize(image: list[list[tuple[int, int, int, int]]], size: int) -> list[list[tuple[int, int, int, int]]]:
    """Уменьшение с усреднением по площади (в premultiplied-виде)."""
    source = len(image)
    if size == source:
        return image
    horizontal = area_weights(source, size)
    vertical = area_weights(source, size)
    out: list[list[tuple[int, int, int, int]]] = []
    for y in range(size):
        row: list[tuple[int, int, int, int]] = []
        for x in range(size):
            r = g = b = a = 0.0
            for sy, wy in vertical[y]:
                for sx, wx in horizontal[x]:
                    pr, pg, pb, pa = image[sy][sx]
                    r += pr * pa * wy * wx
                    g += pg * pa * wy * wx
                    b += pb * pa * wy * wx
                    a += pa * wy * wx
            if a <= 0:
                row.append((0, 0, 0, 0))
            else:
                row.append(
                    (
                        round(r / a),
                        round(g / a),
                        round(b / a),
                        round(a / (scale_sum(vertical[y]) * scale_sum(horizontal[x]))),
                    )
                )
        out.append(row)
    return out


def scale_sum(items: list[tuple[int, float]]) -> float:
    return sum(weight for _, weight in items)


def dib_bytes(image: list[list[tuple[int, int, int, int]]]) -> bytes:
    """Несжатый 32-битный DIB с маской прозрачности (формат ICO)."""
    height = len(image)
    width = len(image[0])
    header = struct.pack(
        "<IiiHHIIiiII",
        40,  # biSize
        width,
        height * 2,  # XOR + AND
        1,  # biPlanes
        32,  # biBitCount
        0,  # biCompression
        width * height * 4,
        0,
        0,
        0,
        0,
    )
    pixels = bytearray()
    mask = bytearray()
    mask_stride = ((width + 31) // 32) * 4
    for row in reversed(image):
        for r, g, b, a in row:
            pixels += bytes((b, g, r, a))
        bits = bytearray(mask_stride)
        for x, (_, _, _, a) in enumerate(row):
            if a == 0:
                bits[x // 8] |= 0x80 >> (x % 8)
        mask += bits
    return header + bytes(pixels) + bytes(mask)


def main() -> None:
    RES.mkdir(parents=True, exist_ok=True)
    base = render(BASE)
    images = {size: resize(base, size) for size in SIZES}

    blobs = [dib_bytes(images[size]) for size in SIZES]
    header = struct.pack("<HHH", 0, 1, len(SIZES))
    offset = 6 + 16 * len(SIZES)
    entries = bytearray()
    for size, blob in zip(SIZES, blobs, strict=True):
        entries += struct.pack(
            "<BBBBHHII",
            0 if size >= 256 else size,
            0 if size >= 256 else size,
            0,
            0,
            1,
            32,
            len(blob),
            offset,
        )
        offset += len(blob)
    (RES / "arc.ico").write_bytes(header + bytes(entries) + b"".join(blobs))

    rgba = bytearray()
    for row in images[64]:
        for r, g, b, a in row:
            rgba += bytes((r, g, b, a))
    (RES / "arc-64.rgba").write_bytes(bytes(rgba))

    print(f"arc.ico: {len(SIZES)} размеров, {(RES / 'arc.ico').stat().st_size} байт")
    print(f"arc-64.rgba: {len(rgba)} байт")


if __name__ == "__main__":
    main()
