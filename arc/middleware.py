"""ASGI-middleware: безопасные заголовки и лимит размера тела запроса."""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from arc.config import Settings
from arc.netutil import is_secure_request
from arc.security import generate_token

DEFAULT_CSP = (
    "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; "
    "object-src 'none'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; media-src 'none'; worker-src 'none'; manifest-src 'self'"
)


class BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """Отклоняет запросы, тело которых превышает лимит, до его чтения."""

    def __init__(self, app: ASGIApp, max_body: int) -> None:
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
        content_length = headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > self.max_body:
                    await self._reject(send)
                    return
            except ValueError:
                await self._reject(send, status=400, text="Некорректный заголовок Content-Length")
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body:
                    raise BodyTooLarge
            return message

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, send_wrapper)
        except BodyTooLarge:
            if response_started:
                raise
            await self._reject(send)

    @staticmethod
    async def _reject(
        send: Send, status: int = 413, text: str = "Размер запроса превышает допустимый лимит"
    ) -> None:
        response = PlainTextResponse(text, status_code=status)
        await response({"type": "http"}, None, send)  # type: ignore[arg-type]


class SecurityHeadersMiddleware:
    """Добавляет безопасные заголовки и запрещает кеширование приватных ответов."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings
        self.csp = DEFAULT_CSP

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_static = path.startswith("/static/")
        request = Request(scope)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
                headers.setdefault(
                    "Permissions-Policy",
                    "accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), "
                    "microphone=(), payment=(), usb=()",
                )
                headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
                headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
                headers.setdefault("Content-Security-Policy", self.csp)
                if "cache-control" not in headers:
                    if is_static:
                        headers["Cache-Control"] = "public, max-age=31536000, immutable"
                    else:
                        headers["Cache-Control"] = "no-store"
                if self.settings.enable_hsts and is_secure_request(request, self.settings):
                    headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
            await send(message)

        await self.app(scope, receive, send_wrapper)


class AnonymousCsrfMiddleware:
    """Выдаёт подписанный CSRF-токен анонимным посетителям форм (вход, регистрация, приглашение).

    Токен кладётся в cookie ``arc_csrf`` и в форму. Злоумышленник не может прочитать cookie
    с чужого сайта, поэтому не может подделать значение формы (защита от login-CSRF).
    """

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in {"GET", "HEAD"}:
            await self.app(scope, receive, send)
            return

        from arc.deps import ANON_CSRF_COOKIE, sign_anon_csrf, verify_anon_csrf

        headers = list(scope.get("headers", []))
        cookie_value = ""
        for key, value in headers:
            if key == b"cookie":
                for part in value.decode("latin-1").split(";"):
                    name, _, raw = part.strip().partition("=")
                    if name == ANON_CSRF_COOKIE:
                        cookie_value = raw
        new_cookie = ""
        if verify_anon_csrf(cookie_value, self.settings) is None:
            new_cookie = sign_anon_csrf(generate_token(24), self.settings)
            kept = [(key, value) for key, value in headers if key != b"cookie"]
            existing = next((value for key, value in headers if key == b"cookie"), b"").decode("latin-1")
            joined = (
                f"{existing}; {ANON_CSRF_COOKIE}={new_cookie}"
                if existing
                else f"{ANON_CSRF_COOKIE}={new_cookie}"
            )
            scope = dict(scope)
            scope["headers"] = kept + [(b"cookie", joined.encode("latin-1"))]

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start" and new_cookie:
                secure = (
                    "; Secure"
                    if self.settings.cookie_secure or is_secure_request(Request(scope), self.settings)
                    else ""
                )
                MutableHeaders(scope=message).append(
                    "set-cookie",
                    f"{ANON_CSRF_COOKIE}={new_cookie}; Path=/; HttpOnly; SameSite=Lax; Max-Age=43200{secure}",
                )
            await send(message)

        await self.app(scope, receive, send_wrapper)
