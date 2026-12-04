"""JSON API: устройства (регистрация, heartbeat, каталог, статусы) и обратные вызовы CI.

Сервер никогда не отправляет устройству команды или аргументы запуска. Клиент
передаёт только статусы после явного действия пользователя.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import selectinload

from arc.audit import record as audit_record
from arc.catalog import download_url, latest_published_versions, publish_version
from arc.config import Settings
from arc.constants import (
    CONSENT_VERSION,
    DEVICE_COLLECTED_FIELDS,
    PRIVACY_NOTICE_VERSION,
    AppStatus,
    ArtifactState,
    AvStatus,
    BuildStatus,
    InstallStatus,
    JobKind,
    VersionStatus,
)
from arc.deps import Auth, get_auth, get_db, get_settings, get_storage, get_store
from arc.devices import DeviceError, authenticate, register_device, register_guest_device, touch
from arc.devices import revoke as revoke_device
from arc.downloads import serve_file
from arc.integrations import ci as ci_integration
from arc.jobs import enqueue
from arc.models import App, BuildJob, Device, InstallEvent, User, Version, utcnow
from arc.netutil import client_ip, user_agent
from arc.notifications import notify
from arc.packages import PackageError
from arc.ratelimit import hit
from arc.settings_store import SettingsStore
from arc.storage import Storage
from arc.uploads import UploadError, receive_package

router = APIRouter(prefix="/api", include_in_schema=False)


class RegisterRequest(BaseModel):
    """Регистрация устройства.

    Без кода создаётся гостевое устройство: клиент готов к работе сразу после
    запуска. С кодом устройство привязывается к аккаунту (необязательно).
    """

    model_config = ConfigDict(extra="forbid")

    code: str = Field(default="", max_length=32)
    device_uid: str = Field(min_length=16, max_length=64)
    name: str = Field(default="", max_length=100)
    client_version: str = Field(default="", max_length=40)
    consent: bool = True
    consent_version: str = Field(default="", max_length=20)


class HeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_version: str = Field(default="", max_length=40)


class InstallEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_id: str = Field(min_length=32, max_length=32)
    status: InstallStatus
    detail: str = Field(default="", max_length=200)


class BuildCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["success", "failed"]
    message: str = Field(default="", max_length=500)
    run_url: str = Field(default="", max_length=500)
    log_tail: str = Field(default="", max_length=20_000)


def get_device(request: Request, db: Annotated[OrmSession, Depends(get_db)]) -> Device:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Требуется токен устройства")
    device = authenticate(db, header[7:].strip())
    if device is None:
        raise HTTPException(status_code=401, detail="Регистрация недействительна или отозвана")
    return device


def _version_payload(version: Version | None, settings: Settings) -> dict[str, Any] | None:
    if version is None:
        return None
    artifact = version.artifact
    file_payload = None
    if artifact is not None and artifact.state == ArtifactState.PUBLIC.value:
        signature = artifact.signature or {}
        file_payload = {
            "filename": artifact.filename,
            "size": artifact.size,
            "sha256": artifact.sha256,
            "content_type": artifact.content_type,
            "download_url": download_url(artifact, settings),
            "signature": {
                "present": bool(signature.get("present")),
                "verified": signature.get("verified"),
                "signer": signature.get("signer", ""),
                "notes": signature.get("notes", []),
            },
            "antivirus": artifact.av_status,
        }
    return {
        "id": version.id,
        "version": version.version,
        "published_at": version.published_at.isoformat() if version.published_at else None,
        "changelog": version.changelog,
        "supported_windows": version.supported_windows or [],
        "architectures": version.architectures or [],
        "file": file_payload,
    }


MAX_VERSIONS_PER_APP = 20


def _published_versions(db: OrmSession, app_ids: list[str]) -> dict[str, list[Version]]:
    """Все опубликованные версии приложений: новые сверху, не больше MAX_VERSIONS_PER_APP."""
    if not app_ids:
        return {}
    rows = list(
        db.execute(
            select(Version)
            .where(Version.app_id.in_(app_ids), Version.status == VersionStatus.PUBLISHED.value)
            .order_by(Version.published_at.desc(), Version.created_at.desc())
            .options(selectinload(Version.artifact))
        ).scalars()
    )
    grouped: dict[str, list[Version]] = {}
    for version in rows:
        bucket = grouped.setdefault(version.app_id, [])
        if len(bucket) < MAX_VERSIONS_PER_APP:
            bucket.append(version)
    return grouped


def _app_payload(
    app: App,
    version: Version | None,
    settings: Settings,
    versions: list[Version] | None = None,
) -> dict[str, Any]:
    return {
        "slug": app.slug,
        "name": app.name,
        "summary": app.summary,
        "category": app.category,
        "publisher": app.publisher,
        "publisher_verified": app.publisher_verified,
        "website_url": app.website_url,
        "license": app.license,
        "page_url": f"/apps/{app.slug}",
        "latest": _version_payload(version, settings),
        "versions": [_version_payload(item, settings) for item in (versions or [])],
    }


def is_admin_request(request: Request) -> bool:
    """Администратор не ограничивается лимитами запросов: он управляет сервером."""
    auth = getattr(request.state, "auth", None)
    return bool(auth is not None and auth.is_admin)


def _rate_limit(
    db: OrmSession, request: Request, settings: Settings, key: str, limit: int, window: int
) -> None:
    if is_admin_request(request):
        return
    result = hit(db, f"api:{key}:{client_ip(request, settings)}", limit, window)
    if not result.allowed:
        db.commit()
        raise HTTPException(
            status_code=429,
            detail="Слишком много запросов",
            headers={"Retry-After": str(result.retry_after)},
        )


# --- Устройства ---


@router.get("/v1/privacy")
def privacy_info(
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
) -> dict[str, Any]:
    """Сведения, которые клиент показывает пользователю перед регистрацией."""
    return {
        "service": "ARC",
        "base_url": settings.app_base_url,
        "privacy_url": f"{settings.app_base_url}/privacy",
        "consent_version": CONSENT_VERSION,
        "privacy_notice_version": PRIVACY_NOTICE_VERSION,
        "purpose": "Показ назначенных вам приложений и статуса ваших загрузок.",
        "collected_fields": list(DEVICE_COLLECTED_FIELDS),
        "not_collected": [
            "Содержимое файлов",
            "История браузера",
            "Нажатия клавиш",
            "Скриншоты",
            "Список установленных программ",
        ],
        "heartbeat_interval_seconds": store.get(db, "devices.heartbeat_interval_seconds"),
        "server_time": utcnow().isoformat(),
    }


@router.post("/v1/devices/register")
def register(
    payload: RegisterRequest,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
) -> JSONResponse:
    ip = client_ip(request, settings)
    code = (payload.code or "").strip()
    guest = not code
    if guest:
        # Гостевая регистрация без кода: ограничение по числу устройств с одного адреса.
        _rate_limit(db, request, settings, "register-guest", 60, 300)
    else:
        _rate_limit(db, request, settings, "register", 10, 300)
        code_limit = hit(db, f"api:register-code:{ip}", 6, 900, block_seconds=900)
        if not code_limit.allowed:
            db.commit()
            raise HTTPException(status_code=429, detail="Слишком много попыток. Повторите позже.")
    try:
        if guest:
            device, token = register_guest_device(
                db,
                device_uid=payload.device_uid,
                name=payload.name,
                client_version=payload.client_version,
                ip=ip,
                user_agent=user_agent(request),
            )
        else:
            device, token = register_device(
                db,
                code=code,
                device_uid=payload.device_uid,
                name=payload.name,
                client_version=payload.client_version,
                consent=payload.consent,
                consent_version=payload.consent_version,
                ip=ip,
                user_agent=user_agent(request),
            )
    except DeviceError as exc:
        db.commit()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    return JSONResponse(
        {
            "device_id": device.id,
            "token": token,
            "guest": device.is_guest,
            "heartbeat_interval_seconds": store.get(db, "devices.heartbeat_interval_seconds"),
            "server_time": utcnow().isoformat(),
        },
        status_code=201,
    )


@router.post("/v1/devices/heartbeat")
def heartbeat(
    payload: HeartbeatRequest,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    device: Annotated[Device, Depends(get_device)],
) -> dict[str, Any]:
    """Сообщает, что клиент запущен. Ответ содержит только настройки, без команд."""
    _rate_limit(db, request, settings, "heartbeat", 30, 60)
    updated = touch(db, device, payload.client_version)
    db.commit()
    return {
        "ok": True,
        "heartbeat_enabled": updated,
        "heartbeat_interval_seconds": store.get(db, "devices.heartbeat_interval_seconds"),
        "server_time": utcnow().isoformat(),
    }


@router.delete("/v1/devices/me", status_code=204)
def revoke_self(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    device: Annotated[Device, Depends(get_device)],
) -> Response:
    """Пользователь отзывает регистрацию прямо из клиента."""
    revoke_device(db, device, None, ip=client_ip(request, settings))
    db.commit()
    return Response(status_code=204)


@router.get("/v1/catalog")
def catalog(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> dict[str, Any]:
    """Опубликованный каталог (доступен без регистрации устройства)."""
    _rate_limit(db, request, settings, "catalog", 120, 60)
    apps = list(
        db.execute(select(App).where(App.status == AppStatus.PUBLISHED.value).order_by(App.name)).scalars()
    )
    versions = latest_published_versions(db, [app.id for app in apps])
    history = _published_versions(db, [app.id for app in apps])
    db.commit()
    return {
        "items": [
            _app_payload(app, versions.get(app.id), settings, history.get(app.id, []))
            for app in apps
        ]
    }


@router.get("/v1/client/latest")
def client_latest(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> dict[str, Any]:
    """Последняя опубликованная версия клиента ARC для самообновления."""
    _rate_limit(db, request, settings, "client-latest", 120, 60)
    app = db.execute(
        select(App).where(
            App.slug == settings.installer_app_slug, App.status == AppStatus.PUBLISHED.value
        )
    ).scalar_one_or_none()
    version: Version | None = None
    if app is not None:
        version = latest_published_versions(db, [app.id]).get(app.id)
    db.commit()
    payload = _version_payload(version, settings)
    return {
        "available": payload is not None and payload["file"] is not None,
        "slug": settings.installer_app_slug,
        "version": payload,
    }


@router.get("/v1/assignments")
def assignments(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    device: Annotated[Device, Depends(get_device)],
) -> dict[str, Any]:
    """Назначенные пользователю приложения. Назначение ничего не устанавливает."""
    from arc.assignments import visible_for_user

    _rate_limit(db, request, settings, "assignments", 60, 60)
    if device.user_id is None:
        # Гостевое устройство: персональных назначений нет, доступен весь каталог.
        db.commit()
        return {"items": []}
    items = visible_for_user(db, device.user_id)
    db.commit()
    return {
        "items": [
            {
                **_app_payload(item.app, item.version, settings),
                "assignment_id": item.assignment.id,
                "assigned_at": item.assignment.created_at.isoformat(),
                "note": item.assignment.note,
            }
            for item in items
        ]
    }


@router.post("/v1/install-events", status_code=201)
def install_event(
    payload: InstallEventRequest,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    device: Annotated[Device, Depends(get_device)],
) -> dict[str, Any]:
    """Статус загрузки/установки после явного действия пользователя."""
    _rate_limit(db, request, settings, "install-events", 60, 60)
    version = db.get(Version, payload.version_id)
    if version is None or version.status != VersionStatus.PUBLISHED.value:
        raise HTTPException(status_code=404, detail="Версия не найдена или не опубликована")
    event = InstallEvent(
        device_id=device.id,
        version_id=version.id,
        status=payload.status.value,
        detail=payload.detail.strip(),
    )
    db.add(event)
    db.flush()
    audit_record(
        db,
        action="device.install_event",
        entity_type="version",
        entity_id=version.id,
        details={"device_id": device.id, "status": payload.status.value},
        ip=client_ip(request, settings),
    )
    db.commit()
    return {"ok": True, "event_id": event.id}


# --- CI ---


def _build_or_404(db: OrmSession, build_id: str) -> BuildJob:
    build = db.get(BuildJob, build_id)
    if build is None:
        raise HTTPException(status_code=404, detail="Сборка не найдена")
    return build


def _callback_build(build_id: str, request: Request, db: Annotated[OrmSession, Depends(get_db)]) -> BuildJob:
    build = _build_or_404(db, build_id)
    if not ci_integration.check_callback_token(
        build, request.headers.get(ci_integration.CALLBACK_HEADER, "")
    ):
        raise HTTPException(status_code=403, detail="Недействительный токен обратного вызова")
    return build


@router.get("/ci/builds/{build_id}/source")
def ci_source(
    build_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    """Отдаёт архив исходников внешнему CI по токену с коротким сроком действия."""
    _rate_limit(db, request, settings, "ci-source", 30, 60)
    build = _build_or_404(db, build_id)
    if not ci_integration.check_source_token(build, request.headers.get(ci_integration.SOURCE_HEADER, "")):
        raise HTTPException(status_code=403, detail="Недействительный или истёкший токен исходников")
    artifact = build.source_artifact
    if (
        artifact is None
        or artifact.state == ArtifactState.DELETED.value
        or not storage.exists(artifact.storage_key)
    ):
        raise HTTPException(status_code=410, detail="Исходники больше не доступны")
    db.commit()
    return serve_file(
        request,
        storage.path(artifact.storage_key),
        settings=settings,
        filename=artifact.filename,
        content_type="application/zip",
        etag=artifact.sha256,
        cache_seconds=0,
    )


@router.post("/ci/builds/{build_id}/artifact", status_code=201)
async def ci_artifact(
    build_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> dict[str, Any]:
    """Принимает собранный пакет из CI в карантин."""
    _rate_limit(db, request, settings, "ci-artifact", 20, 60)
    build = _callback_build(build_id, request, db)
    if build.status not in {BuildStatus.BUILDING.value, BuildStatus.QUEUED.value}:
        raise HTTPException(status_code=409, detail="Сборка уже завершена")
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(status_code=400, detail="Не передан файл")
    try:
        result = await receive_package(
            upload,  # type: ignore[arg-type]
            db=db,
            storage=storage,
            settings=settings,
            store=store,
            user=None,
            source="ci",
        )
    except (UploadError, PackageError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    artifact = result.artifact
    build.result_artifact_id = artifact.id
    build.result_filename = artifact.filename
    if build.status == BuildStatus.QUEUED.value:
        build.status = BuildStatus.BUILDING.value
        build.started_at = utcnow()
    audit_record(
        db,
        action="build.artifact_received",
        entity_type="build",
        entity_id=build.id,
        details={"artifact_id": artifact.id, "sha256": artifact.sha256, "size": artifact.size},
        ip=client_ip(request, settings),
    )
    db.commit()
    return {"ok": True, "artifact_id": artifact.id, "sha256": artifact.sha256, "size": artifact.size}


@router.post("/ci/builds/{build_id}/complete")
def ci_complete(
    build_id: str,
    payload: BuildCompleteRequest,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> dict[str, Any]:
    """Завершение сборки: успех или ошибка. Публикация — только после проверки."""
    _rate_limit(db, request, settings, "ci-complete", 20, 60)
    build = _callback_build(build_id, request, db)
    if build.status in {BuildStatus.PUBLISHED.value, BuildStatus.PENDING_REVIEW.value}:
        return {"ok": True, "status": build.status}
    build.ci_message = payload.message.strip()
    build.ci_run_url = payload.run_url.strip()
    build.log_excerpt = ci_integration.sanitize_log(payload.log_tail)
    build.finished_at = utcnow()
    build.callback_token_hash = None
    build.source_token_hash = None

    if payload.status == "failed" or build.result_artifact_id is None:
        build.status = BuildStatus.FAILED.value
        if payload.status == "success":
            build.ci_message = "CI сообщил об успехе, но не загрузил пакет"
    else:
        build.status = BuildStatus.PENDING_REVIEW.value
        _try_auto_publish(db, build, settings, store, storage)

    if build.source_artifact_id:
        enqueue(db, JobKind.CLEANUP_SOURCE.value, {"artifact_id": build.source_artifact_id})
    audit_record(
        db,
        action="build.completed",
        entity_type="build",
        entity_id=build.id,
        details={"result": payload.status, "status": build.status},
        ip=client_ip(request, settings),
    )
    db.commit()
    return {"ok": True, "status": build.status}


def _try_auto_publish(
    db: OrmSession, build: BuildJob, settings: Settings, store: SettingsStore, storage: Storage
) -> None:
    """Автопубликация: только если владелец явно включил её и проверки пройдены."""
    if not store.get(db, "publishing.auto_publish_ci"):
        return
    artifact = build.result_artifact
    if artifact is None:
        return
    signature = artifact.signature or {}
    if not signature.get("present") or signature.get("verified") is not True:
        build.ci_message = "Автопубликация отклонена: подпись пакета не подтверждена"
        return
    if artifact.av_status != AvStatus.CLEAN.value:
        build.ci_message = "Автопубликация отклонена: антивирусная проверка не пройдена"
        return
    app = db.get(App, build.app_id)
    if app is None:
        return
    version = db.execute(
        select(Version).where(Version.app_id == app.id, Version.version == build.version)
    ).scalar_one_or_none()
    if version is None:
        version = Version(
            app_id=app.id,
            version=build.version,
            status=VersionStatus.PENDING_REVIEW.value,
            artifact_id=artifact.id,
            changelog="Сборка из CI",
            created_by=build.requested_by,
        )
        db.add(version)
        db.flush()
    actor = db.get(User, build.requested_by) if build.requested_by else None
    try:
        publish_version(db, version=version, actor=actor, settings=settings, store=store, storage=storage)
    except Exception as exc:  # noqa: BLE001
        build.ci_message = f"Автопубликация отклонена: {exc}"
        return
    build.status = BuildStatus.PUBLISHED.value
    for owner in _owners(db):
        notify(
            db,
            user_id=owner.id,
            kind="info",
            title=f"Сборка {app.name} {build.version} опубликована автоматически",
            body="Проверки подписи и антивируса пройдены.",
            link=f"/admin/builds/{build.id}",
        )


def _owners(db: OrmSession) -> list[User]:
    from arc.constants import Role

    return list(
        db.execute(select(User).where(User.role == Role.OWNER.value, User.is_active.is_(True))).scalars()
    )
