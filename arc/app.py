"""Фабрика приложения ARC."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.staticfiles import StaticFiles

from arc import __version__
from arc.config import Settings, load_settings
from arc.db import build_engine, build_session_factory
from arc.deps import AuthRequired, Forbidden, MfaSetupRequired, ReauthRequired
from arc.middleware import AnonymousCsrfMiddleware, BodyLimitMiddleware, SecurityHeadersMiddleware
from arc.routers import account as account_router
from arc.routers import api, auth, files, health, public
from arc.routers.admin import router as admin_router
from arc.settings_store import SettingsStore
from arc.storage import Storage
from arc.templating import STATIC_DIR, build_templates, render
from arc.urls import safe_next

logger = logging.getLogger("arc")

ERROR_TITLES = {
    400: "Некорректный запрос",
    401: "Требуется вход",
    403: "Доступ запрещён",
    404: "Страница не найдена",
    405: "Метод не поддерживается",
    413: "Слишком большой запрос",
    429: "Слишком много запросов",
    500: "Внутренняя ошибка сервера",
    503: "Сервис временно недоступен",
}


def _wants_json(request: Request) -> bool:
    if request.url.path.startswith("/api/"):
        return True
    accept = request.headers.get("accept", "")
    return "application/json" in accept and "text/html" not in accept


def _error_response(request: Request, status_code: int, message: str) -> Response:
    if _wants_json(request):
        return JSONResponse({"detail": message}, status_code=status_code)
    try:
        return render(
            request,
            "errors/error.html",
            {
                "status_code": status_code,
                "title": ERROR_TITLES.get(status_code, "Ошибка"),
                "message": message,
            },
            status_code=status_code,
        )
    except Exception:  # noqa: BLE001 — шаблон не должен ломать ответ об ошибке
        return JSONResponse({"detail": message}, status_code=status_code)


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AuthRequired)
    async def _auth_required(request: Request, exc: AuthRequired) -> Response:
        if _wants_json(request):
            return JSONResponse({"detail": "Требуется вход"}, status_code=401)
        auth = getattr(request.state, "auth", None)
        target = "/login"
        if (
            auth is not None
            and auth.user is not None
            and auth.session is not None
            and auth.user.mfa_enabled
            and not auth.session.mfa_verified
        ):
            target = "/mfa"
        next_url = safe_next(exc.next_url, "")
        location = f"{target}?next={quote(next_url, safe='/')}" if next_url else target
        return RedirectResponse(location, status_code=303)

    @app.exception_handler(Forbidden)
    async def _forbidden(request: Request, exc: Forbidden) -> Response:
        return _error_response(request, 403, exc.message)

    @app.exception_handler(MfaSetupRequired)
    async def _mfa_required(request: Request, _exc: MfaSetupRequired) -> Response:
        if _wants_json(request):
            return JSONResponse({"detail": "Сначала настройте MFA"}, status_code=403)
        return RedirectResponse("/account/mfa/setup", status_code=303)

    @app.exception_handler(ReauthRequired)
    async def _reauth_required(request: Request, exc: ReauthRequired) -> Response:
        if _wants_json(request):
            return JSONResponse({"detail": "Подтвердите пароль"}, status_code=403)
        next_url = safe_next(exc.next_url, "/account")
        return RedirectResponse(f"/reauth?next={quote(next_url, safe='/')}", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        message = exc.detail if isinstance(exc.detail, str) else "Ошибка обработки запроса"
        if exc.status_code == 404 and message == "Not Found":
            message = "Такой страницы нет. Проверьте адрес или вернитесь в каталог."
        response = _error_response(request, exc.status_code, message)
        if exc.headers:
            for key, value in exc.headers.items():
                response.headers.setdefault(key, value)
        return response

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> Response:
        if _wants_json(request):
            return JSONResponse(
                {"detail": "Некорректные данные запроса", "errors": exc.errors()}, status_code=422
            )
        return _error_response(request, 400, "Переданы некорректные данные. Проверьте форму и повторите.")

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> Response:
        # В публичный ответ не попадают детали исключения и traceback.
        logger.exception("Необработанная ошибка на %s %s", request.method, request.url.path, exc_info=exc)
        return _error_response(
            request, 500, "Произошла ошибка на сервере. Попробуйте позже или сообщите администратору."
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    docs_enabled = not settings.is_production
    app = FastAPI(
        title="ARC",
        version=__version__,
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.state.settings = settings
    app.state.engine = build_engine(settings)
    app.state.session_factory = build_session_factory(app.state.engine)
    app.state.storage = Storage(settings.storage_dir, settings.storage_quota_mb * 1024 * 1024)
    app.state.settings_store = SettingsStore(settings)
    # В production шаблоны не меняются: не проверяем файлы на диске при каждом рендере.
    app.state.templates = build_templates(auto_reload=not settings.is_production)

    app.add_middleware(SecurityHeadersMiddleware, settings=settings)
    app.add_middleware(AnonymousCsrfMiddleware, settings=settings)
    app.add_middleware(BodyLimitMiddleware, max_body=settings.max_upload_bytes + 2 * 1024 * 1024)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Content-Type", "X-CSRF-Token", "Authorization"],
        )

    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    _register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(public.router)
    app.include_router(auth.router)
    app.include_router(account_router.router)
    app.include_router(admin_router)
    app.include_router(api.router)
    app.include_router(files.router)
    return app


def app_factory() -> Any:
    return create_app()
