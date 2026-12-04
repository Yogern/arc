"""Интеграция Google Drive для резервных копий каталога (необязательная).

OAuth 2.0, минимальный доступ ``drive.file`` (файлы, созданные самим ARC) и
``email`` (чтобы показать подключённый аккаунт). Refresh token хранится только
на сервере, зашифрованным отдельным ключом ``APP_ENCRYPTION_KEY``.

Если OAuth не настроен, модуль честно сообщает «не подключено» — никаких
фиктивных статусов.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session

from arc.config import Settings
from arc.constants import Role
from arc.models import Integration, OAuthState, User, utcnow
from arc.security import decrypt_secret, encrypt_secret

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
SCOPES = (
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid",
)
INTEGRATION_NAME = "google_drive"
ROOT_FOLDER = "ARC Backups"
STATE_TTL = timedelta(minutes=10)
HTTP_TIMEOUT = 30.0


class DriveError(RuntimeError):
    pass


def _request(method: str, url: str, **kwargs: Any) -> httpx.Response:
    """Единая точка HTTP-запросов (в тестах подменяется)."""
    with httpx.Client(timeout=HTTP_TIMEOUT) as client:
        response = client.request(method, url, **kwargs)
    return response


def _check(response: httpx.Response, action: str) -> httpx.Response:
    if response.status_code >= 400:
        detail = response.text[:300]
        raise DriveError(f"{action}: HTTP {response.status_code}: {detail}")
    return response


# --- Состояние интеграции ---


def get_integration(db: Session) -> Integration:
    integration = db.get(Integration, INTEGRATION_NAME)
    if integration is None:
        integration = Integration(name=INTEGRATION_NAME, enabled=False, status="not_configured")
        db.add(integration)
        db.flush()
    return integration


def is_connected(db: Session, settings: Settings) -> bool:
    if not settings.google_configured:
        return False
    integration = db.get(Integration, INTEGRATION_NAME)
    return bool(
        integration and integration.enabled and integration.status == "connected" and integration.secrets_enc
    )


def get_refresh_token(db: Session, settings: Settings) -> str | None:
    integration = db.get(Integration, INTEGRATION_NAME)
    if integration is None or not integration.secrets_enc:
        return None
    data = decrypt_secret(settings, integration.secrets_enc)
    if not data:
        return None
    try:
        return json.loads(data).get("refresh_token")
    except ValueError:
        return None


def disconnect(db: Session) -> None:
    integration = get_integration(db)
    integration.enabled = False
    integration.status = "not_configured"
    integration.secrets_enc = None
    integration.account = ""
    integration.connected_at = None
    integration.last_error = ""
    db.flush()


# --- OAuth ---


def start_oauth(db: Session, settings: Settings, user: User) -> str:
    """Создаёт одноразовый state и возвращает URL авторизации Google."""
    if not settings.google_configured:
        raise DriveError("Google OAuth не настроен: задайте GOOGLE_CLIENT_ID и GOOGLE_CLIENT_SECRET")
    state = secrets.token_urlsafe(32)
    db.add(
        OAuthState(
            state=state,
            purpose=INTEGRATION_NAME,
            user_id=user.id,
            expires_at=utcnow() + STATE_TTL,
        )
    )
    db.flush()
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri_effective,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def finish_oauth(db: Session, settings: Settings, state: str, code: str) -> str:
    """Проверяет state, обменивает code на токены и сохраняет refresh token. Возвращает email."""
    row = db.get(OAuthState, state)
    now = utcnow()
    if row is None or row.purpose != INTEGRATION_NAME or row.used_at is not None or row.expires_at <= now:
        raise DriveError("Сессия подключения истекла или уже использована. Начните подключение заново.")
    if not code:
        raise DriveError("Google не вернул код авторизации")
    row.used_at = now

    response = _request(
        "POST",
        TOKEN_URL,
        data={
            "code": code,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "redirect_uri": settings.google_redirect_uri_effective,
            "grant_type": "authorization_code",
        },
    )
    _check(response, "Обмен кода на токен")
    tokens = response.json()
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise DriveError(
            "Google не вернул refresh token. Отзовите доступ приложения в настройках аккаунта "
            "и подключите снова."
        )
    access_token = tokens.get("access_token", "")
    email = _fetch_email(access_token)

    integration = get_integration(db)
    integration.enabled = True
    integration.status = "connected"
    integration.account = email
    integration.connected_at = now
    integration.last_error = ""
    integration.config = {
        "scopes": list(SCOPES),
        "root_folder": ROOT_FOLDER,
        "redirect_uri": settings.google_redirect_uri_effective,
    }
    integration.secrets_enc = encrypt_secret(settings, json.dumps({"refresh_token": refresh_token}))
    db.flush()
    return email


def _fetch_email(access_token: str) -> str:
    if not access_token:
        return ""
    try:
        response = _request("GET", USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"})
        if response.status_code < 400:
            return str(response.json().get("email", ""))
    except (httpx.HTTPError, ValueError):
        pass
    return ""


def get_access_token(db: Session, settings: Settings) -> str:
    refresh_token = get_refresh_token(db, settings)
    if not refresh_token:
        raise DriveError("Google Drive не подключён")
    response = _request(
        "POST",
        TOKEN_URL,
        data={
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    _check(response, "Обновление access token")
    token = response.json().get("access_token")
    if not token:
        raise DriveError("Google не вернул access token")
    return str(token)


# --- Drive API ---


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def find_folder(token: str, name: str, parent_id: str | None) -> str | None:
    clauses = [
        f"name = '{name}'",
        f"mimeType = '{FOLDER_MIME}'",
        "trashed = false",
    ]
    if parent_id:
        clauses.append(f"'{parent_id}' in parents")
    query = " and ".join(clauses)
    response = _request(
        "GET",
        DRIVE_FILES_URL,
        params={"q": query, "fields": "files(id,name)", "pageSize": 10, "supportsAllDrives": True},
        headers=_auth(token),
    )
    _check(response, "Поиск папки")
    files = response.json().get("files", [])
    return files[0]["id"] if files else None


def create_folder(token: str, name: str, parent_id: str | None) -> str:
    body: dict[str, Any] = {"name": name, "mimeType": FOLDER_MIME}
    if parent_id:
        body["parents"] = [parent_id]
    response = _request(
        "POST",
        DRIVE_FILES_URL,
        json=body,
        params={"fields": "id", "supportsAllDrives": True},
        headers=_auth(token),
    )
    _check(response, "Создание папки")
    return str(response.json()["id"])


def ensure_folder(token: str, name: str, parent_id: str | None = None) -> str:
    return find_folder(token, name, parent_id) or create_folder(token, name, parent_id)


def ensure_backup_folder(token: str, at=None) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    """Структура ``ARC Backups/YYYY/MM``. Возвращает (id корня, id папки месяца)."""
    moment = at or utcnow()
    root = ensure_folder(token, ROOT_FOLDER, None)
    year = ensure_folder(token, moment.strftime("%Y"), root)
    month = ensure_folder(token, moment.strftime("%m"), year)
    return root, month


def upload_file(token: str, folder_id: str, filename: str, data: bytes, mime: str) -> str:
    boundary = "arc-boundary-" + secrets.token_hex(8)
    metadata = json.dumps({"name": filename, "parents": [folder_id]}).encode("utf-8")
    body = b"".join(
        [
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
            metadata,
            f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode(),
            data,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    response = _request(
        "POST",
        DRIVE_UPLOAD_URL,
        params={"uploadType": "multipart", "fields": "id,name", "supportsAllDrives": True},
        headers={**_auth(token), "Content-Type": f"multipart/related; boundary={boundary}"},
        content=body,
    )
    _check(response, "Загрузка файла в Google Drive")
    return str(response.json()["id"])


def download_file(token: str, file_id: str) -> bytes:
    response = _request(
        "GET",
        f"{DRIVE_FILES_URL}/{file_id}",
        params={"alt": "media", "supportsAllDrives": True},
        headers=_auth(token),
    )
    _check(response, "Скачивание файла из Google Drive")
    return response.content


def delete_file(token: str, file_id: str) -> None:
    response = _request(
        "DELETE",
        f"{DRIVE_FILES_URL}/{file_id}",
        params={"supportsAllDrives": True},
        headers=_auth(token),
    )
    if response.status_code not in (200, 204, 404):
        _check(response, "Удаление файла из Google Drive")


@dataclass
class DriveStatus:
    configured: bool
    connected: bool
    account: str
    connected_at: Any
    last_error: str


def status(db: Session, settings: Settings) -> DriveStatus:
    integration = db.get(Integration, INTEGRATION_NAME)
    return DriveStatus(
        configured=settings.google_configured,
        connected=is_connected(db, settings),
        account=integration.account if integration else "",
        connected_at=integration.connected_at if integration else None,
        last_error=integration.last_error if integration else "",
    )


def check_connection(db: Session, settings: Settings) -> tuple[bool, str]:
    """Проверяет, что токен работает и папка резервных копий доступна."""
    try:
        token = get_access_token(db, settings)
        ensure_backup_folder(token)
    except DriveError as exc:
        integration = get_integration(db)
        integration.last_error = str(exc)[:500]
        db.flush()
        return False, str(exc)
    except httpx.HTTPError as exc:
        return False, f"Сетевая ошибка: {exc}"
    integration = get_integration(db)
    integration.last_error = ""
    db.flush()
    return True, "Подключение работает, папка ARC Backups доступна"


def owners(db: Session) -> list[User]:
    from sqlalchemy import select

    return list(
        db.execute(select(User).where(User.role == Role.OWNER.value, User.is_active.is_(True))).scalars()
    )
