"""Зависимости FastAPI: сессия, пользователь, роли, CSRF, повторное подтверждение."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated
from urllib.parse import urlparse

from fastapi import Depends
from sqlalchemy.orm import Session as OrmSession
from starlette.requests import Request

from arc.config import Settings
from arc.constants import ADMIN_ROLES, STAFF_WRITE_ROLES, Role
from arc.models import AuthSession, User, utcnow
from arc.netutil import client_ip
from arc.security import constant_time_eq, hash_token
from arc.settings_store import SettingsStore
from arc.storage import Storage

REAUTH_WINDOW = timedelta(minutes=15)
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ANON_CSRF_COOKIE = "arc_csrf"


def sign_anon_csrf(token: str, settings: Settings) -> str:
    """Подписывает анонимный CSRF-токен ключом сервера (защита от подделки cookie)."""
    digest = hmac.new(settings.secret_key.encode("utf-8"), token.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{token}.{digest}"


def verify_anon_csrf(value: str, settings: Settings) -> str | None:
    """Возвращает токен, если подпись верна, иначе None."""
    token, sep, digest = value.partition(".")
    if not sep or not token or len(token) > 128:
        return None
    expected = sign_anon_csrf(token, settings)
    if not constant_time_eq(expected, value):
        return None
    return token


class AuthRequired(Exception):
    """Требуется вход. Для HTML-страниц — редирект на форму входа."""

    def __init__(self, next_url: str = "") -> None:
        super().__init__("Требуется вход")
        self.next_url = next_url


class Forbidden(Exception):
    """Доступ запрещён."""

    def __init__(self, message: str = "Недостаточно прав для выполнения операции") -> None:
        super().__init__(message)
        self.message = message


class MfaSetupRequired(Exception):
    """Администратору нужно сначала настроить MFA."""


class ReauthRequired(Exception):
    """Для важной операции нужно повторно ввести пароль."""

    def __init__(self, next_url: str = "") -> None:
        super().__init__("Требуется подтверждение пароля")
        self.next_url = next_url


@dataclass
class Auth:
    user: User | None = None
    session: AuthSession | None = None
    anon_csrf: str = ""

    @property
    def is_authenticated(self) -> bool:
        return self.user is not None

    @property
    def role(self) -> Role | None:
        return self.user.role_enum if self.user else None

    @property
    def is_admin(self) -> bool:
        return self.role in ADMIN_ROLES

    @property
    def can_write(self) -> bool:
        return self.role in STAFF_WRITE_ROLES

    @property
    def is_owner(self) -> bool:
        return self.role == Role.OWNER

    @property
    def csrf_token(self) -> str:
        if self.session:
            return self.session.csrf_token
        return self.anon_csrf

    @property
    def mfa_verified(self) -> bool:
        return bool(self.session and self.session.mfa_verified)

    @property
    def reauth_fresh(self) -> bool:
        if not self.session or not self.session.reauth_at:
            return False
        return utcnow() - self.session.reauth_at <= REAUTH_WINDOW


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_storage(request: Request) -> Storage:
    return request.app.state.storage


def get_store(request: Request) -> SettingsStore:
    return request.app.state.settings_store


def get_templates(request: Request):  # type: ignore[no-untyped-def]
    return request.app.state.templates


def get_db(request: Request) -> Iterator[OrmSession]:
    session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


def get_auth(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
) -> Auth:
    auth = _resolve_auth(request, db, settings, store)
    request.state.auth = auth
    return auth


def _resolve_auth(request: Request, db: OrmSession, settings: Settings, store: SettingsStore) -> Auth:
    anon = verify_anon_csrf(request.cookies.get(ANON_CSRF_COOKIE, ""), settings) or ""
    token = request.cookies.get(settings.session_cookie_name)
    if not token or len(token) > 256:
        return Auth(anon_csrf=anon)
    session = db.get(AuthSession, hash_token(token))
    if session is None:
        return Auth(anon_csrf=anon)
    now = utcnow()
    if session.expires_at <= now:
        db.delete(session)
        db.commit()
        return Auth(anon_csrf=anon)
    user = db.get(User, session.user_id)
    if user is None or not user.is_active:
        db.delete(session)
        db.commit()
        return Auth(anon_csrf=anon)

    ttl = timedelta(hours=int(store.get(db, "security.session_ttl_hours")))
    dirty = False
    if session.expires_at - now < ttl / 2:
        session.expires_at = now + ttl
        dirty = True
    if (now - session.last_seen_at).total_seconds() > 60:
        session.last_seen_at = now
        dirty = True
    if dirty:
        db.commit()
    return Auth(user=user, session=session)


def require_user(request: Request, auth: Annotated[Auth, Depends(get_auth)]) -> User:
    if not auth.is_authenticated:
        raise AuthRequired(request.url.path)
    if auth.session and not auth.session.mfa_verified and auth.user and auth.user.mfa_enabled:
        raise AuthRequired(request.url.path)
    assert auth.user is not None
    return auth.user


def require_admin(
    request: Request,
    auth: Annotated[Auth, Depends(get_auth)],
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
) -> User:
    if not auth.is_authenticated:
        raise AuthRequired(request.url.path)
    user = auth.user
    assert user is not None
    if not auth.is_admin:
        raise Forbidden("Раздел доступен только администраторам")
    if auth.session and not auth.session.mfa_verified:
        raise AuthRequired(request.url.path)
    if store.get(db, "security.require_mfa_for_admins") and not user.mfa_enabled:
        raise MfaSetupRequired()
    return user


def require_writer(
    request: Request,
    auth: Annotated[Auth, Depends(get_auth)],
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
) -> User:
    user = require_admin(request, auth, db, store)
    if not auth.can_write:
        raise Forbidden("Роль «Наблюдатель» не позволяет изменять данные")
    return user


def require_owner(
    request: Request,
    auth: Annotated[Auth, Depends(get_auth)],
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
) -> User:
    user = require_admin(request, auth, db, store)
    if not auth.is_owner:
        raise Forbidden("Операция доступна только владельцу каталога")
    return user


def require_reauth(request: Request, auth: Annotated[Auth, Depends(get_auth)]) -> User:
    if not auth.is_authenticated:
        raise AuthRequired(request.url.path)
    if not auth.reauth_fresh:
        raise ReauthRequired(request.url.path)
    assert auth.user is not None
    return auth.user


def _origin_allowed(request: Request, settings: Settings) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = request.headers.get("host", "")
    request_host = host.split(":", 1)[0].lower()
    base_host = urlparse(settings.app_base_url).hostname or ""
    return parsed.hostname.lower() in {request_host, base_host.lower()}


def verify_csrf_header(
    request: Request,
    auth: Annotated[Auth, Depends(get_auth)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """Проверка CSRF для JSON-запросов: токен передаётся в заголовке X-CSRF-Token."""
    if request.method not in UNSAFE_METHODS:
        return
    if not auth.session:
        raise Forbidden("Сессия недействительна. Обновите страницу и повторите действие.")
    token = request.headers.get("x-csrf-token", "")
    if not token or not constant_time_eq(token, auth.session.csrf_token):
        raise Forbidden("Недействительный CSRF-токен. Обновите страницу и повторите действие.")
    if not _origin_allowed(request, settings):
        raise Forbidden("Запрос отклонён: недопустимый источник (Origin).")


async def read_form(request: Request, auth: Annotated[Auth, Depends(get_auth)]):  # type: ignore[no-untyped-def]
    """Читает форму и сразу проверяет CSRF-токен."""
    form = await request.form()
    if request.method in UNSAFE_METHODS:
        settings: Settings = request.app.state.settings
        token = str(form.get("_csrf") or request.headers.get("x-csrf-token") or "")
        if auth.session:
            valid = bool(token) and constant_time_eq(token, auth.session.csrf_token)
        else:
            # Анонимные формы (вход, регистрация, приглашение): двойная отправка подписанного cookie.
            valid = bool(token) and bool(auth.anon_csrf) and constant_time_eq(token, auth.anon_csrf)
        if not valid:
            raise Forbidden("Недействительный CSRF-токен. Обновите страницу и повторите действие.")
        if not _origin_allowed(request, settings):
            raise Forbidden("Запрос отклонён: недопустимый источник (Origin).")
    return form


def client_address(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> str:
    return client_ip(request, settings)
