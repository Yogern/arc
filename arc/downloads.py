"""Потоковая отдача файлов с поддержкой HTTP Range, ETag и корректного кеширования."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from arc.config import Settings

CHUNK = 256 * 1024
INTERNAL_PREFIX = "/arc-internal/"


def parse_range(header: str, size: int) -> tuple[int, int] | None:
    """Разбирает ``Range: bytes=...``. Возвращает (start, end) или None, если диапазон недопустим."""
    if not header or not header.startswith("bytes=") or size <= 0:
        return None
    spec = header[len("bytes=") :].strip()
    if "," in spec:  # множественные диапазоны не поддерживаем — отдаём 416
        return None
    start_text, sep, end_text = spec.partition("-")
    if not sep:
        return None
    try:
        if not start_text:
            length = int(end_text)
            if length <= 0:
                return None
            start = max(0, size - length)
            end = size - 1
        else:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return None
    return start, min(end, size - 1)


def file_iterator(path: Path, start: int, length: int) -> Iterator[bytes]:
    with path.open("rb") as fh:
        fh.seek(start)
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def content_disposition(filename: str, inline: bool = False) -> str:
    disposition = "inline" if inline else "attachment"
    ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in filename) or "file"
    encoded = quote(filename, safe="")
    return f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


def cache_control(seconds: int, immutable: bool = True) -> str:
    if seconds <= 0:
        return "no-store"
    value = f"public, max-age={seconds}"
    return value + ", immutable" if immutable else value


def serve_file(
    request: Request,
    path: Path,
    *,
    settings: Settings,
    filename: str,
    content_type: str,
    etag: str,
    cache_seconds: int,
    inline: bool = False,
    storage_key: str | None = None,
    immutable: bool = True,
) -> Response:
    """Отдаёт файл потоково, не загружая его целиком в память."""
    try:
        size = path.stat().st_size
    except OSError:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})

    headers = {
        "Accept-Ranges": "bytes",
        "ETag": f'"{etag}"',
        "Content-Type": content_type,
        "Content-Disposition": content_disposition(filename, inline=inline),
        "Cache-Control": cache_control(cache_seconds, immutable=immutable),
        "X-Content-Type-Options": "nosniff",
    }

    range_header = request.headers.get("range")
    if range_header:
        if_range = request.headers.get("if-range")
        if if_range and if_range.strip('"') != etag:
            range_header = None

    start, end = 0, size - 1
    status = 200
    if range_header and request.method == "GET":
        parsed = parse_range(range_header, size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={**headers, "Content-Range": f"bytes */{size}", "Content-Length": "0"},
            )
        start, end = parsed
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    length = (end - start + 1) if size > 0 else 0
    headers["Content-Length"] = str(length)

    if settings.use_x_accel_redirect and storage_key and not range_header:
        # Файл отдаёт nginx из внутреннего location; Python не читает тело.
        headers["X-Accel-Redirect"] = INTERNAL_PREFIX + storage_key
        return Response(status_code=200, headers=headers)

    if request.method == "HEAD":
        return Response(status_code=status, headers=headers)
    return StreamingResponse(
        file_iterator(path, start, length),
        status_code=status,
        headers=headers,
        media_type=content_type,
    )
