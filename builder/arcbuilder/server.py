"""HTTP-сервер сборщика: webhook от ARC, проверка состояния и страницы заданий.

Сервер построен на стандартной библиотеке: один процесс, поток на соединение,
никаких внешних пакетов. Все ответы содержат ``Content-Length``, поэтому
соединения могут переиспользоваться.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import socket
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol
from urllib.parse import urlsplit

from . import __version__, page
from .config import Config
from .jobs import QueueFull, WebhookError

logger = logging.getLogger("builder")

MAX_WEBHOOK_BYTES = 64 * 1024
MAX_FAILED_ATTEMPTS = 10
ATTEMPT_WINDOW_SECONDS = 60.0
ADMIN_USER = "admin"
JSON_TYPE = "application/json; charset=utf-8"
HTML_TYPE = "text/html; charset=utf-8"
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
}


class Service(Protocol):
    """Что HTTP-серверу нужно от службы сборщика."""

    config: Config

    def health(self) -> dict[str, Any]: ...

    def info(self) -> dict[str, Any]: ...

    def jobs(self, limit: int | None = None) -> list[dict[str, Any]]: ...

    def job(self, job_id: str) -> dict[str, Any] | None: ...

    def accept(self, payload: Any) -> tuple[dict[str, Any], int]: ...


def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    """Подпись задания ARC: ``sha256=<hex>`` от тела запроса и общего секрета."""
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), (signature or "").strip().encode("utf-8"))


class LoginLimiter:
    """Счётчик неудачных попыток входа по адресу клиента."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._attempts: dict[str, list[float]] = {}

    def allow(self, address: str) -> bool:
        moment = time.monotonic()
        with self._lock:
            if len(self._attempts) > 512:
                self._attempts = {
                    key: stamps
                    for key, stamps in self._attempts.items()
                    if stamps and stamps[-1] > moment - ATTEMPT_WINDOW_SECONDS
                }
            stamps = [
                stamp for stamp in self._attempts.get(address, []) if stamp > moment - ATTEMPT_WINDOW_SECONDS
            ]
            if len(stamps) >= MAX_FAILED_ATTEMPTS:
                self._attempts[address] = stamps
                return False
            stamps.append(moment)
            self._attempts[address] = stamps
            return True

    def reset(self, address: str) -> None:
        with self._lock:
            self._attempts.pop(address, None)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"ARC Builder/{__version__}"
    sys_version = ""
    timeout = 30
    limiter = LoginLimiter()

    @property
    def service(self) -> Service:
        return self.server.service  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802 — имя задано стандартом
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()

    # --- Маршрутизация ---

    def _dispatch(self, method: str) -> None:
        self._body_read = method != "POST"
        try:
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if method == "POST":
                if path == "/hooks/build":
                    self._webhook()
                else:
                    self._json(method, 404, {"detail": "Такой страницы нет"})
                return
            if path == "/healthz":
                self._json(method, 200, self.service.health())
            elif path in {"/", "/jobs"}:
                self._guard(
                    method,
                    lambda: self._html(
                        method, 200, page.render_index(self.service.info(), self.service.jobs(100))
                    ),
                )
            elif path.startswith("/jobs/"):
                job_id = path.removeprefix("/jobs/")
                self._guard(method, lambda: self._job_page(method, job_id))
            elif path == "/api/jobs":
                self._guard(method, lambda: self._json(method, 200, {"jobs": self.service.jobs(100)}))
            elif path.startswith("/api/jobs/"):
                job_id = path.removeprefix("/api/jobs/")
                self._guard(method, lambda: self._job_json(method, job_id))
            else:
                self._html(method, 404, page.render_message(404, "Такой страницы нет."))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001 — ответ клиенту важнее подробностей
            logger.exception("Ошибка обработки запроса %s %s", method, self.path)
            try:
                self._json(method, 500, {"detail": "Внутренняя ошибка сборщика"})
            except OSError:
                self.close_connection = True

    def _method_not_allowed(self) -> None:
        self._body_read = False
        self._json(self.command or "GET", 405, {"detail": "Метод не поддерживается"})

    def _job_page(self, method: str, job_id: str) -> None:
        job = self.service.job(job_id)
        if job is None:
            self._html(method, 404, page.render_message(404, "Задание не найдено."))
            return
        self._html(method, 200, page.render_job(self.service.info(), job))

    def _job_json(self, method: str, job_id: str) -> None:
        job = self.service.job(job_id)
        if job is None:
            self._json(method, 404, {"detail": "Задание не найдено"})
            return
        self._json(method, 200, job)

    # --- Задание от ARC ---

    def _webhook(self) -> None:
        method = "POST"
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._json(method, 411, {"detail": "Нужен заголовок Content-Length"})
            return
        try:
            length = int(raw_length)
        except ValueError:
            self._json(method, 400, {"detail": "Некорректный заголовок Content-Length"})
            return
        if length < 0 or length > MAX_WEBHOOK_BYTES:
            self._json(method, 413, {"detail": f"Задание больше {MAX_WEBHOOK_BYTES // 1024} КБ"})
            return
        body = self.rfile.read(length)
        self._body_read = True
        if len(body) != length:
            self._json(method, 400, {"detail": "Тело запроса короче Content-Length"})
            return
        if self.headers.get("X-ARC-Event", "") != "build.requested":
            self._json(method, 400, {"detail": "Неизвестное событие"})
            return
        if not verify_signature(
            body, self.headers.get("X-ARC-Signature", ""), self.service.config.webhook_secret
        ):
            self._json(method, 401, {"detail": "Подпись задания не совпала"})
            return
        try:
            payload = json.loads(body)
        except ValueError:
            self._json(method, 400, {"detail": "Тело запроса не является JSON"})
            return
        try:
            result, status = self.service.accept(payload)
        except WebhookError as exc:
            self._json(method, exc.status, {"detail": exc.message})
            return
        except QueueFull:
            self._json(method, 503, {"detail": "Очередь сборщика заполнена. Повторите сборку позже."})
            return
        self._json(method, status, result)

    # --- Доступ к страницам ---

    def _guard(self, method: str, action: Callable[[], None]) -> None:
        if self._authorized(method):
            action()

    def _authorized(self, method: str) -> bool:
        header = self.headers.get("Authorization", "")
        if header[:6].lower() == "basic ":
            try:
                decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                decoded = ""
            user, _, password = decoded.partition(":")
            expected_user = ADMIN_USER.encode("utf-8")
            expected_password = self.service.config.admin_password.encode("utf-8")
            if hmac.compare_digest(user.encode("utf-8"), expected_user) and hmac.compare_digest(
                password.encode("utf-8"), expected_password
            ):
                self.limiter.reset(self.client_address[0])
                return True
        if not self.limiter.allow(self.client_address[0]):
            self._json(method, 429, {"detail": "Слишком много попыток входа. Подождите минуту."})
            return False
        self._html(
            method,
            401,
            page.render_message(401, "Введите имя admin и пароль сборщика."),
            {"WWW-Authenticate": 'Basic realm="ARC Builder", charset="UTF-8"'},
        )
        return False

    # --- Ответы ---

    def _json(self, method: str, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(method, status, body, JSON_TYPE)

    def _html(self, method: str, status: int, text: str, headers: dict[str, str] | None = None) -> None:
        self._send(method, status, text.encode("utf-8"), HTML_TYPE, headers)

    def _send(
        self,
        method: str,
        status: int,
        body: bytes,
        content_type: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        if not self._body_read:
            # Тело запроса не прочитано: продолжать соединение нельзя.
            self.send_header("Connection", "close")
            self.close_connection = True
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(body)
        if self.service.config.access_log:
            logger.info("%s %s %s → %s", self.client_address[0], method, urlsplit(self.path).path, status)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Стандартные ответы на некорректные запросы — в том же формате, что и остальные."""
        if getattr(self, "request_version", self.default_request_version) == "HTTP/0.9":
            # Иначе ответ уйдёт без строки состояния и заголовков — клиент его не поймёт.
            self.request_version = "HTTP/1.1"
        self._body_read = False
        try:
            self._json(self.command or "GET", int(code), {"detail": message or "Некорректный запрос"})
        except (OSError, AttributeError, TypeError, ValueError):
            self.close_connection = True

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — имя задано стандартом
        """Журнал запросов ведёт ``_send``; стандартный вывод в stderr не нужен."""


class BuilderHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, host: str, port: int, service: Service) -> None:
        self.service = service
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), Handler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, BrokenPipeError | ConnectionResetError | TimeoutError):
            return
        logger.warning("Соединение с %s завершилось ошибкой: %s", client_address[0], error)
