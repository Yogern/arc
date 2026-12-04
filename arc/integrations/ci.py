"""Интеграция с внешним изолированным CI для сборки пакетов.

ARC никогда не собирает исходники в веб-процессе. Сборка выполняется во внешнем
CI, которому ARC отправляет подписанный webhook с одноразовыми токенами:

  * CI скачивает архив исходников по одноразовому токену;
  * собирает пакет в собственной изолированной среде;
  * загружает готовый пакет обратно в карантин ARC;
  * сообщает результат.

Если CI не настроен, интерфейс показывает «сборка не подключена», а загрузка
исходников блокируется.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from arc.config import Settings
from arc.constants import BuildStatus
from arc.models import App, BuildJob, User, utcnow
from arc.security import constant_time_eq, hash_token

SOURCE_TOKEN_TTL = timedelta(hours=6)
CALLBACK_TOKEN_TTL = timedelta(hours=6)
CALLBACK_HEADER = "X-ARC-Callback-Token"
SOURCE_HEADER = "X-ARC-Source-Token"


class CiError(RuntimeError):
    pass


def sign_payload(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    if not signature or not secret:
        return False
    return constant_time_eq(sign_payload(body, secret), signature.strip())


def issue_tokens(db: Session, build: BuildJob) -> tuple[str, str]:
    """Создаёт одноразовые токены: для скачивания исходников и для обратных вызовов."""
    source_token = secrets.token_urlsafe(32)
    callback_token = secrets.token_urlsafe(32)
    build.source_token_hash = hash_token(source_token)
    build.source_token_expires_at = utcnow() + SOURCE_TOKEN_TTL
    build.callback_token_hash = hash_token(callback_token)
    db.flush()
    return source_token, callback_token


def build_webhook_payload(
    settings: Settings,
    build: BuildJob,
    app: App,
    source_filename: str,
    source_sha256: str,
    source_size: int,
    source_token: str,
    callback_token: str,
) -> dict[str, Any]:
    base = settings.app_base_url
    return {
        "build_id": build.id,
        "app": {"id": app.id, "slug": app.slug, "name": app.name},
        "version": build.version,
        "source": {
            "url": f"{base}/api/ci/builds/{build.id}/source",
            "header": SOURCE_HEADER,
            "token": source_token,
            "filename": source_filename,
            "sha256": source_sha256,
            "size": source_size,
        },
        "callback": {
            "artifact_url": f"{base}/api/ci/builds/{build.id}/artifact",
            "complete_url": f"{base}/api/ci/builds/{build.id}/complete",
            "header": CALLBACK_HEADER,
            "token": callback_token,
        },
        "result_filename": build.result_filename,
    }


def send_webhook(settings: Settings, payload: dict[str, Any]) -> tuple[bool, str]:
    """Отправляет задание в CI. Возвращает (успех, сообщение)."""
    import httpx

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        with httpx.Client(timeout=30.0) as client:
            response = client.post(
                settings.ci_webhook_url,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-ARC-Signature": sign_payload(body, settings.ci_webhook_secret),
                    "X-ARC-Event": "build.requested",
                },
            )
    except httpx.HTTPError as exc:
        return False, f"Не удалось связаться с CI: {exc}"
    if response.status_code >= 400:
        return False, f"CI ответил HTTP {response.status_code}: {response.text[:200]}"
    return True, "Задание отправлено в CI"


def trigger(db: Session, settings: Settings, build: BuildJob) -> None:
    """Переводит сборку в статус «собирается» и отправляет webhook. Вызывается worker-ом."""
    app = db.get(App, build.app_id)
    source = build.source_artifact
    if app is None or source is None:
        raise CiError("Сборка ссылается на отсутствующее приложение или исходники")
    source_token, callback_token = issue_tokens(db, build)
    payload = build_webhook_payload(
        settings,
        build,
        app,
        source.filename,
        source.sha256,
        source.size,
        source_token,
        callback_token,
    )
    ok, message = send_webhook(settings, payload)
    build.ci_provider = settings.ci_provider_name
    if ok:
        build.status = BuildStatus.BUILDING.value
        build.started_at = utcnow()
        build.ci_message = message
    else:
        build.status = BuildStatus.FAILED.value
        build.finished_at = utcnow()
        build.ci_message = message[:500]
    db.flush()


def check_callback_token(build: BuildJob, token: str) -> bool:
    """Одноразовый токен обратного вызова: действует 6 часов с начала сборки."""
    if not build.callback_token_hash or not token:
        return False
    if build.started_at is not None and build.started_at + CALLBACK_TOKEN_TTL <= utcnow():
        return False
    return constant_time_eq(hash_token(token), build.callback_token_hash)


def check_source_token(build: BuildJob, token: str) -> bool:
    if not build.source_token_hash or not token:
        return False
    if build.source_token_expires_at is None or build.source_token_expires_at <= utcnow():
        return False
    return constant_time_eq(hash_token(token), build.source_token_hash)


def consume_source_token(db: Session, build: BuildJob) -> None:
    build.source_token_hash = None
    build.source_token_expires_at = None
    db.flush()


def sanitize_log(text: str) -> str:
    """Оставляет только последние строки журнала CI (без секретов ARC)."""
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return "\n".join(lines[-40:])[:4000]


@dataclass
class CiStatus:
    configured: bool
    provider: str
    webhook_url: str


def status(settings: Settings) -> CiStatus:
    return CiStatus(
        configured=settings.ci_configured,
        provider=settings.ci_provider_name,
        webhook_url=settings.ci_webhook_url,
    )


def can_request_build(settings: Settings) -> bool:
    return settings.ci_configured


def requested_by_label(db: Session, build: BuildJob) -> str:
    user = db.get(User, build.requested_by) if build.requested_by else None
    return user.email if user else "—"
