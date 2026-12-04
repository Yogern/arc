"""HTTP-клиент к основному серверу ARC.

Три операции: скачать архив исходников, загрузить собранный пакет и сообщить
результат. Запросы идут напрямую через ``http.client``: без перенаправлений
(одноразовый токен не должен уйти на другой узел) и потоком, без загрузки
файлов в память.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import logging
import secrets
import ssl
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .util import format_size

CHUNK = 256 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
USER_AGENT = f"ARC Builder/{__version__}"
ATTEMPTS = 3
logger = logging.getLogger("builder")


class ArcError(RuntimeError):
    """Ошибка обращения к ARC. Сообщение можно показать администратору."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class ArcClient:
    def __init__(self, base_url: str, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # --- Вспомогательное ---

    def _target(self, url: str) -> str:
        if not url.startswith(f"{self.base_url}/"):
            raise ArcError(f"адрес {url[:120]} не относится к основному серверу ARC")
        parts = urlsplit(url)
        target = parts.path or "/"
        return f"{target}?{parts.query}" if parts.query else target

    def _connect(self, url: str) -> http.client.HTTPConnection:
        parts = urlsplit(url)
        if parts.scheme == "https":
            return http.client.HTTPSConnection(
                parts.hostname, parts.port, timeout=self.timeout, context=ssl.create_default_context()
            )
        if parts.scheme == "http":
            return http.client.HTTPConnection(parts.hostname, parts.port, timeout=self.timeout)
        raise ArcError(f"недопустимая схема адреса ARC: {parts.scheme!r}")

    @staticmethod
    def _detail(response: http.client.HTTPResponse) -> str:
        try:
            body = response.read(MAX_RESPONSE_BYTES)
        except (OSError, http.client.HTTPException):
            return ""
        text = body.decode("utf-8", "replace").strip()
        try:
            parsed = json.loads(text)
        except ValueError:
            return text[:200]
        detail = parsed.get("detail") if isinstance(parsed, dict) else None
        return str(detail)[:300] if detail else text[:200]

    @staticmethod
    def _close(connection: http.client.HTTPConnection) -> None:
        with contextlib.suppress(OSError):
            connection.close()

    def _retry(self, action: Callable[[int], Any], what: str) -> Any:
        delay = 2.0
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return action(attempt)
            except ArcError as exc:
                if not exc.retryable or attempt == ATTEMPTS:
                    raise
                logger.warning("%s: попытка %s не удалась (%s), повтор через %s с", what, attempt, exc, delay)
            except (OSError, http.client.HTTPException) as exc:
                if attempt == ATTEMPTS:
                    raise ArcError(f"{what}: нет связи с ARC: {exc}") from exc
                logger.warning("%s: попытка %s не удалась (%s), повтор через %s с", what, attempt, exc, delay)
            time.sleep(delay)
            delay *= 2
        raise ArcError(f"{what}: не удалось выполнить запрос")  # pragma: no cover

    # --- Операции ---

    def download_source(
        self,
        url: str,
        header: str,
        token: str,
        dest: Path,
        *,
        max_bytes: int,
        expected_size: int | None,
        expected_sha256: str,
        cancelled: Callable[[], bool],
    ) -> int:
        """Скачивает архив исходников в ``dest`` и сверяет размер и SHA-256."""

        def attempt(_number: int) -> int:
            target = self._target(url)
            connection = self._connect(url)
            try:
                connection.putrequest("GET", target)
                connection.putheader(header, token)
                connection.putheader("User-Agent", USER_AGENT)
                connection.putheader("Accept", "application/octet-stream")
                connection.endheaders()
                response = connection.getresponse()
                if response.status != 200:
                    raise ArcError(
                        f"ARC не отдал исходники: HTTP {response.status} {self._detail(response)}",
                        retryable=response.status >= 500,
                    )
                declared = response.getheader("Content-Length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise ArcError(
                        f"архив исходников ({format_size(int(declared))}) больше лимита сборщика "
                        f"{format_size(max_bytes)}"
                    )
                digest = hashlib.sha256()
                total = 0
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("wb") as sink:
                    while True:
                        if cancelled():
                            raise ArcError("скачивание прервано: сборщик выключается")
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise ArcError(
                                f"архив исходников больше лимита сборщика {format_size(max_bytes)}"
                            )
                        digest.update(chunk)
                        sink.write(chunk)
            finally:
                self._close(connection)
            if expected_size is not None and total != expected_size:
                raise ArcError(
                    f"размер архива не совпал с заданием: {total} байт вместо {expected_size}",
                    retryable=True,
                )
            if expected_sha256 and digest.hexdigest() != expected_sha256.lower():
                raise ArcError("контрольная сумма архива исходников не совпала с заданием", retryable=True)
            return total

        return int(self._retry(attempt, "скачивание исходников"))

    def upload_artifact(
        self,
        url: str,
        header: str,
        token: str,
        path: Path,
        filename: str,
        *,
        cancelled: Callable[[], bool],
    ) -> dict[str, Any]:
        """Отправляет пакет в карантин ARC как ``multipart/form-data``."""
        boundary = f"----arc-builder-{secrets.token_hex(16)}"
        quoted = filename.replace("\\", "%5C").replace('"', "%22")
        preamble = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{quoted}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        epilogue = f"\r\n--{boundary}--\r\n".encode()
        size = path.stat().st_size

        def attempt(_number: int) -> dict[str, Any]:
            target = self._target(url)
            connection = self._connect(url)
            try:
                connection.putrequest("POST", target)
                connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
                connection.putheader("Content-Length", str(len(preamble) + size + len(epilogue)))
                connection.putheader(header, token)
                connection.putheader("User-Agent", USER_AGENT)
                connection.endheaders()
                connection.send(preamble)
                with path.open("rb") as stream:
                    while chunk := stream.read(CHUNK):
                        if cancelled():
                            raise ArcError("отправка прервана: сборщик выключается")
                        connection.send(chunk)
                connection.send(epilogue)
                response = connection.getresponse()
                if response.status not in {200, 201}:
                    raise ArcError(
                        f"ARC отклонил пакет: HTTP {response.status} {self._detail(response)}",
                        retryable=response.status >= 500,
                    )
                body = response.read(MAX_RESPONSE_BYTES)
            finally:
                self._close(connection)
            try:
                parsed = json.loads(body)
            except ValueError:
                return {}
            return parsed if isinstance(parsed, dict) else {}

        return dict(self._retry(attempt, "отправка пакета"))

    def complete(self, url: str, header: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Сообщает ARC об успехе или ошибке сборки."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def attempt(number: int) -> dict[str, Any]:
            target = self._target(url)
            connection = self._connect(url)
            try:
                connection.putrequest("POST", target)
                connection.putheader("Content-Type", "application/json")
                connection.putheader("Content-Length", str(len(body)))
                connection.putheader(header, token)
                connection.putheader("User-Agent", USER_AGENT)
                connection.endheaders()
                connection.send(body)
                response = connection.getresponse()
                if response.status == 403 and number > 1:
                    # Одноразовый токен уже использован: первый запрос дошёл, потерялся только ответ.
                    response.read(MAX_RESPONSE_BYTES)
                    return {"ok": True, "status": "completed_earlier"}
                if response.status != 200:
                    raise ArcError(
                        f"ARC отклонил отчёт о сборке: HTTP {response.status} {self._detail(response)}",
                        retryable=response.status >= 500,
                    )
                data = response.read(MAX_RESPONSE_BYTES)
            finally:
                self._close(connection)
            try:
                parsed = json.loads(data)
            except ValueError:
                return {}
            return parsed if isinstance(parsed, dict) else {}

        return dict(self._retry(attempt, "отчёт о сборке"))


__all__ = ["ArcClient", "ArcError"]
