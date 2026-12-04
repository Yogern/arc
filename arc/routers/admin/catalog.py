"""Админ-панель: сводка, приложения, версии, артефакты, сборки."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession

from arc.audit import record as audit_record
from arc.catalog import (
    CatalogError,
    app_delete_blockers,
    archive_app,
    change_slug,
    compare_versions,
    delete_app,
    delete_version,
    media_url,
    previous_version,
    publish_app,
    publish_version,
    restore_app,
    slug_available,
    slugify,
    unpublish_app,
    unpublish_version,
    validate_slug,
)
from arc.config import Settings
from arc.constants import (
    ARCHITECTURES,
    WINDOWS_VERSIONS,
    AppStatus,
    ArtifactKind,
    ArtifactState,
    AvStatus,
    BuildStatus,
    DistributionRights,
    JobKind,
    VersionStatus,
)
from arc.deps import (
    Auth,
    get_auth,
    get_db,
    get_settings,
    get_storage,
    get_store,
    read_form,
    require_admin,
    require_owner,
    require_reauth,
    require_writer,
)
from arc.jobs import enqueue, last_worker_seen, queue_stats, worker_alive
from arc.models import (
    App,
    AppAsset,
    Artifact,
    Assignment,
    AuditLog,
    BuildJob,
    Device,
    User,
    Version,
    utcnow,
)
from arc.netutil import client_ip, user_agent
from arc.packages import PackageError
from arc.releases import quick_release_upload, suggest_next_version
from arc.routers.auth import flash_and_redirect
from arc.settings_store import SettingsStore, list_categories
from arc.storage import Storage
from arc.templating import render
from arc.uploads import UploadError, delete_asset, receive_image, receive_package, receive_source

router = APIRouter(prefix="/admin", include_in_schema=False)


def _audit_ctx(request: Request, settings: Settings) -> dict[str, Any]:
    return {"ip": client_ip(request, settings), "user_agent": user_agent(request)}


def _checkbox(form: Any, name: str) -> bool:
    return str(form.get(name) or "") in {"on", "1", "true", "да"}


def _multi(form: Any, name: str, allowed: tuple[str, ...]) -> list[str]:
    values = form.getlist(name) if hasattr(form, "getlist") else [form.get(name)]
    return [value for value in values if value in allowed]


def _clean_url(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    if not (value.startswith("https://") or value.startswith("http://")):
        raise CatalogError("Ссылка должна начинаться с https:// или http://")
    if len(value) > 500 or any(ch in value for ch in ("\n", "\r", " ", "\t")):
        raise CatalogError("Некорректная ссылка")
    return value


def _get_app_or_404(db: OrmSession, app_id: str) -> App:
    app = db.get(App, app_id)
    if app is None:
        raise HTTPException(status_code=404)
    return app


@router.get("", response_class=HTMLResponse)
def dashboard(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    counts = {
        "apps": int(db.execute(select(func.count()).select_from(App)).scalar_one()),
        "published": int(
            db.execute(
                select(func.count()).select_from(App).where(App.status == AppStatus.PUBLISHED.value)
            ).scalar_one()
        ),
        "drafts": int(
            db.execute(
                select(func.count()).select_from(App).where(App.status != AppStatus.PUBLISHED.value)
            ).scalar_one()
        ),
        "quarantine": int(
            db.execute(
                select(func.count())
                .select_from(Artifact)
                .where(Artifact.state == ArtifactState.QUARANTINE.value)
            ).scalar_one()
        ),
        "infected": int(
            db.execute(
                select(func.count())
                .select_from(Artifact)
                .where(Artifact.av_status == AvStatus.INFECTED.value)
            ).scalar_one()
        ),
        "builds_pending": int(
            db.execute(
                select(func.count())
                .select_from(BuildJob)
                .where(
                    BuildJob.status.in_(
                        [
                            BuildStatus.QUEUED.value,
                            BuildStatus.BUILDING.value,
                            BuildStatus.PENDING_REVIEW.value,
                        ]
                    )
                )
            ).scalar_one()
        ),
        "devices": int(
            db.execute(
                select(func.count()).select_from(Device).where(Device.revoked_at.is_(None))
            ).scalar_one()
        ),
        "users": int(db.execute(select(func.count()).select_from(User)).scalar_one()),
    }
    recent = list(db.execute(select(AuditLog).order_by(AuditLog.seq.desc()).limit(8)).scalars())
    return render(
        request,
        "admin/dashboard.html",
        {
            "counts": counts,
            "recent": recent,
            "worker_alive": worker_alive(db),
            "worker_seen": last_worker_seen(db),
            "queue": queue_stats(db),
            "usage": storage.usage(),
            "av_configured": settings.av_configured,
            "ci_configured": settings.ci_configured,
            "gdrive_connected": _gdrive_connected(db, settings),
        },
        auth=auth,
        db=db,
    )


def _gdrive_connected(db: OrmSession, settings: Settings) -> bool:
    from arc.integrations import google_drive

    return google_drive.is_connected(db, settings)


# --- Приложения ---


@router.get("/apps", response_class=HTMLResponse)
def apps_list(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
    status: str = Query("", max_length=20),
    q: str = Query("", max_length=120),
) -> HTMLResponse:
    stmt = select(App)
    if status and status in {item.value for item in AppStatus}:
        stmt = stmt.where(App.status == status)
    if q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(App.name.ilike(pattern) | App.slug.ilike(pattern))
    apps = list(db.execute(stmt.order_by(App.updated_at.desc())).scalars())
    version_counts = dict(db.execute(select(Version.app_id, func.count()).group_by(Version.app_id)).all())
    return render(
        request,
        "admin/apps_list.html",
        {
            "apps": apps,
            "version_counts": version_counts,
            "status_filter": status,
            "q": q,
            "statuses": list(AppStatus),
            "categories": list_categories(store, db),
        },
        auth=auth,
        db=db,
    )


@router.get("/apps/new", response_class=HTMLResponse)
def app_new_form(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    artifact: str = Query("", max_length=40),
) -> HTMLResponse:
    prefill: dict[str, Any] = {}
    source_artifact = db.get(Artifact, artifact) if artifact else None
    if source_artifact is not None:
        fields = (source_artifact.package_info or {}).get("fields", {}) or {}
        prefill = {
            "name": fields.get("name", ""),
            "publisher": fields.get("publisher", ""),
            "version": fields.get("version", ""),
            "summary": fields.get("description", ""),
            "architectures": [fields["architecture"]] if fields.get("architecture") in ARCHITECTURES else [],
        }
    return render(
        request,
        "admin/app_form.html",
        {
            "app": None,
            "prefill": prefill,
            "source_artifact": source_artifact,
            "categories": list_categories(store, db),
            "windows_versions": WINDOWS_VERSIONS,
            "architectures": ARCHITECTURES,
            "max_upload_mb": min(
                int(store.get(db, "uploads.max_size_mb")), settings.max_upload_mb or 1_048_576
            ),
            "allowed_extensions": store.get(db, "uploads.allowed_extensions"),
        },
        auth=auth,
        db=db,
    )


@router.post("/apps/inspect")
async def app_inspect_package(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    """Загружает пакет в карантин и разбирает метаданные для предзаполнения карточки."""
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        return flash_and_redirect(auth, db, "/admin/apps/new", "Выберите файл пакета.", "error")
    try:
        result = await receive_package(
            upload, db=db, storage=storage, settings=settings, store=store, user=admin
        )
    except (UploadError, PackageError) as exc:
        db.rollback()
        return flash_and_redirect(auth, db, "/admin/apps/new", str(exc), "error")
    audit_record(
        db,
        action="artifact.uploaded",
        actor=admin,
        entity_type="artifact",
        entity_id=result.artifact.id,
        details={
            "filename": result.artifact.filename,
            "size": result.artifact.size,
            "sha256": result.artifact.sha256,
            "deduplicated": result.deduplicated,
            "purpose": "inspect",
        },
        **_audit_ctx(request, settings),
    )
    message = (
        "Файл уже был загружен ранее — использован существующий."
        if result.deduplicated
        else "Пакет загружен в карантин."
    )
    return flash_and_redirect(auth, db, f"/admin/apps/new?artifact={result.artifact.id}", message)


def _app_fields(form: Any, categories: list[str]) -> dict[str, Any]:
    name = str(form.get("name") or "").strip()
    if not name or len(name) > 120:
        raise CatalogError("Укажите название приложения (до 120 символов)")
    category = str(form.get("category") or "").strip()
    if category not in categories:
        raise CatalogError("Выберите категорию из списка")
    rights = str(form.get("distribution_rights") or DistributionRights.OWN.value)
    if rights not in {item.value for item in DistributionRights}:
        raise CatalogError("Некорректный режим прав распространения")
    return {
        "name": name,
        "summary": str(form.get("summary") or "").strip()[:300],
        "description": str(form.get("description") or "").strip()[:20_000],
        "category": category,
        "publisher": str(form.get("publisher") or "").strip()[:160],
        "publisher_verified": _checkbox(form, "publisher_verified"),
        "website_url": _clean_url(str(form.get("website_url") or "")),
        "license": str(form.get("license") or "").strip()[:200],
        "supported_windows": _multi(form, "supported_windows", WINDOWS_VERSIONS),
        "architectures": _multi(form, "architectures", ARCHITECTURES),
        "distribution_rights": rights,
        "rights_note": str(form.get("rights_note") or "").strip()[:500],
    }


@router.post("/apps/new")
async def app_create(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    try:
        fields = _app_fields(form, list_categories(store, db))
        slug = validate_slug(str(form.get("slug") or "") or slugify(fields["name"]))
        if not slug_available(db, slug):
            raise CatalogError("Такой slug уже занят")
        version_text = str(form.get("version") or "").strip()[:60]
        artifact_id = str(form.get("artifact_id") or "").strip()
        if fields["distribution_rights"] == DistributionRights.OWN.value and not _checkbox(
            form, "rights_confirm"
        ):
            raise CatalogError(
                "Подтвердите право распространения пакета или выберите режим «только официальный источник»"
            )
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, "/admin/apps/new", str(exc), "error")

    app = App(slug=slug, status=AppStatus.DRAFT.value, created_by=admin.id, **fields)
    if fields["distribution_rights"] == DistributionRights.OWN.value:
        app.rights_confirmed_by = admin.id
        app.rights_confirmed_at = utcnow()
    db.add(app)
    db.flush()

    artifact = db.get(Artifact, artifact_id) if artifact_id else None
    if artifact is not None:
        if fields["distribution_rights"] != DistributionRights.OWN.value:
            db.rollback()
            return flash_and_redirect(
                auth,
                db,
                "/admin/apps/new",
                "Для режима «только официальный источник» файлы не прикрепляются.",
                "error",
            )
        if artifact.kind != ArtifactKind.PACKAGE.value:
            db.rollback()
            return flash_and_redirect(
                auth, db, "/admin/apps/new", "Выбранный файл не является пакетом.", "error"
            )
        if not version_text:
            version_text = str((artifact.package_info or {}).get("fields", {}).get("version", "") or "1.0")
        db.add(
            Version(
                app_id=app.id,
                version=version_text,
                status=VersionStatus.PENDING_REVIEW.value,
                artifact_id=artifact.id,
                changelog=str(form.get("changelog") or "").strip()[:5000],
                supported_windows=fields["supported_windows"],
                architectures=fields["architectures"],
                created_by=admin.id,
            )
        )
    audit_record(
        db,
        action="app.created",
        actor=admin,
        entity_type="app",
        entity_id=app.id,
        details={"slug": app.slug, "name": app.name, "rights": app.distribution_rights},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Карточка приложения создана.")


@router.get("/apps/{app_id}", response_class=HTMLResponse)
def app_detail(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    app = _get_app_or_404(db, app_id)
    versions = list(
        db.execute(
            select(Version).where(Version.app_id == app.id).order_by(Version.created_at.desc())
        ).scalars()
    )
    assets = list(
        db.execute(select(AppAsset).where(AppAsset.app_id == app.id).order_by(AppAsset.created_at)).scalars()
    )
    linked = {version.artifact_id for version in versions if version.artifact_id}
    available = [
        artifact
        for artifact in db.execute(
            select(Artifact)
            .where(
                Artifact.state == ArtifactState.QUARANTINE.value,
                Artifact.kind.in_([ArtifactKind.PACKAGE.value, ArtifactKind.CLIENT.value]),
            )
            .order_by(Artifact.created_at.desc())
            .limit(50)
        ).scalars()
        if artifact.id not in linked
    ]
    assignments = list(
        db.execute(
            select(Assignment).where(Assignment.app_id == app.id, Assignment.revoked_at.is_(None))
        ).scalars()
    )
    return render(
        request,
        "admin/app_detail.html",
        {
            "app": app,
            "versions": versions,
            "assets": assets,
            "available_artifacts": available,
            "assignments": assignments,
            "categories": list_categories(store, db),
            "windows_versions": WINDOWS_VERSIONS,
            "architectures": ARCHITECTURES,
            "delete_blockers": app_delete_blockers(db, app),
            "require_clean_av": store.get(db, "publishing.require_clean_av"),
            "max_upload_mb": min(
                int(store.get(db, "uploads.max_size_mb")), settings.max_upload_mb or 1_048_576
            ),
            "allowed_extensions": store.get(db, "uploads.allowed_extensions"),
            "media_url": lambda asset: media_url(asset, settings),
            "next_version": suggest_next_version(versions[0].version if versions else None),
        },
        auth=auth,
        db=db,
    )


@router.post("/apps/{app_id}/quick-release")
async def quick_release(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    """Выпуск обновления одним действием: файл + версия → версия сразу опубликована.

    Без карантина и обязательных проверок: администратор — источник истины.
    """
    app = _get_app_or_404(db, app_id)
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read") or not getattr(upload, "filename", ""):
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Выберите файл обновления.", "error")
    try:
        version = await quick_release_upload(
            app,
            str(form.get("version") or ""),
            upload,  # type: ignore[arg-type]
            db=db,
            storage=storage,
            settings=settings,
            store=store,
            actor=admin,
            changelog=str(form.get("changelog") or ""),
        )
    except (CatalogError, PackageError) as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", str(exc), "error")
    except OSError as exc:
        db.rollback()
        return flash_and_redirect(
            auth, db, f"/admin/apps/{app.id}", f"Не удалось сохранить файл: {exc}", "error"
        )
    db.commit()
    return flash_and_redirect(
        auth,
        db,
        f"/admin/apps/{app.id}",
        f"Обновление {version.version} опубликовано и сразу доступно клиентам.",
    )


@router.post("/apps/{app_id}/edit")
async def app_edit(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    app = _get_app_or_404(db, app_id)
    try:
        fields = _app_fields(form, list_categories(store, db))
        # Права распространения меняются только через подтверждение владельцем прав.
        fields.pop("distribution_rights")
        fields.pop("rights_note")
        slug = validate_slug(str(form.get("slug") or app.slug))
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", str(exc), "error")
    try:
        change_slug(db, app, slug)
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", str(exc), "error")
    for key, value in fields.items():
        setattr(app, key, value)
    app.updated_at = utcnow()
    audit_record(
        db,
        action="app.updated",
        actor=admin,
        entity_type="app",
        entity_id=app.id,
        details={"slug": app.slug, "name": app.name},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Карточка обновлена.")


@router.post("/apps/{app_id}/rights")
async def app_rights(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    """Подтверждение права распространения — обязательно перед публикацией файлов."""
    app = _get_app_or_404(db, app_id)
    rights = str(form.get("distribution_rights") or app.distribution_rights)
    if rights not in {item.value for item in DistributionRights}:
        raise HTTPException(status_code=400)
    note = str(form.get("rights_note") or "").strip()[:500]
    if rights == DistributionRights.OWN.value:
        if not _checkbox(form, "rights_confirm"):
            return flash_and_redirect(
                auth, db, f"/admin/apps/{app.id}", "Отметьте подтверждение права распространения.", "error"
            )
        if not note:
            return flash_and_redirect(
                auth,
                db,
                f"/admin/apps/{app.id}",
                "Укажите основание: лицензия, договор или письменное разрешение.",
                "error",
            )
        app.rights_confirmed_by = admin.id
        app.rights_confirmed_at = utcnow()
    else:
        published_with_files = db.execute(
            select(Version.id).where(
                Version.app_id == app.id,
                Version.artifact_id.is_not(None),
                Version.status == VersionStatus.PUBLISHED.value,
            )
        ).first()
        if published_with_files:
            return flash_and_redirect(
                auth,
                db,
                f"/admin/apps/{app.id}",
                "Сначала снимите с публикации версии с файлами: распространение запрещено.",
                "error",
            )
        app.rights_confirmed_by = None
        app.rights_confirmed_at = None
    app.distribution_rights = rights
    app.rights_note = note
    app.updated_at = utcnow()
    audit_record(
        db,
        action="app.rights_changed",
        actor=admin,
        entity_type="app",
        entity_id=app.id,
        details={"rights": rights, "note": note},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Права распространения обновлены.")


@router.post("/apps/{app_id}/status")
async def app_status(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    app = _get_app_or_404(db, app_id)
    action = str(form.get("action") or "")
    try:
        if action == "publish":
            publish_app(db, app)
        elif action == "unpublish":
            unpublish_app(db, app)
        elif action == "archive":
            if str(form.get("confirm") or "").strip() != app.slug:
                raise CatalogError("Введите slug приложения для подтверждения архивации")
            archive_app(db, app)
        elif action == "restore":
            restore_app(db, app)
        else:
            raise CatalogError("Неизвестное действие")
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", str(exc), "error")
    audit_record(
        db,
        action=f"app.{action}",
        actor=admin,
        entity_type="app",
        entity_id=app.id,
        details={"slug": app.slug, "status": app.status},
        **_audit_ctx(request, settings),
    )
    messages = {
        "publish": "Приложение опубликовано.",
        "unpublish": "Приложение снято с публикации.",
        "archive": "Приложение перенесено в архив.",
        "restore": "Приложение возвращено в черновики.",
    }
    return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", messages[action])


@router.post("/apps/{app_id}/delete")
async def app_delete(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    app = _get_app_or_404(db, app_id)
    if str(form.get("confirm") or "").strip() != app.slug:
        return flash_and_redirect(
            auth, db, f"/admin/apps/{app.id}", "Введите slug приложения для подтверждения.", "error"
        )
    slug = app.slug
    try:
        delete_app(db, app, storage)
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", str(exc), "error")
    audit_record(
        db,
        action="app.deleted",
        actor=admin,
        entity_type="app",
        entity_id=app_id,
        details={"slug": slug},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/apps", "Приложение удалено.")


# --- Изображения ---


@router.post("/apps/{app_id}/assets")
async def asset_upload(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    app = _get_app_or_404(db, app_id)
    kind = str(form.get("kind") or "screenshot")
    if kind not in {"icon", "screenshot"}:
        raise HTTPException(status_code=400)
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Выберите файл изображения.", "error")
    try:
        asset = await receive_image(upload, db=db, storage=storage, app=app, user=admin, asset_kind=kind)
    except UploadError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", str(exc), "error")
    audit_record(
        db,
        action="asset.uploaded",
        actor=admin,
        entity_type="asset",
        entity_id=asset.id,
        details={"app_id": app.id, "kind": kind, "size": asset.size},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Изображение добавлено.")


@router.post("/assets/{asset_id}/delete")
async def asset_delete(
    asset_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    asset = db.get(AppAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404)
    app_id = asset.app_id
    if db.get(App, app_id) is not None:
        db.execute(App.__table__.update().where(App.icon_asset_id == asset.id).values(icon_asset_id=None))
    delete_asset(db, storage, asset)
    audit_record(
        db,
        action="asset.deleted",
        actor=admin,
        entity_type="asset",
        entity_id=asset_id,
        details={"app_id": app_id},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/apps/{app_id}", "Изображение удалено.")


# --- Версии ---


@router.post("/apps/{app_id}/versions/new")
async def version_create(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    app = _get_app_or_404(db, app_id)
    version_text = str(form.get("version") or "").strip()[:60]
    if not version_text:
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Укажите номер версии.", "error")
    if db.execute(
        select(Version.id).where(Version.app_id == app.id, Version.version == version_text)
    ).first():
        return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Такая версия уже существует.", "error")

    upload = form.get("file")
    artifact_id = str(form.get("artifact_id") or "").strip()
    artifact: Artifact | None = None
    if upload is not None and hasattr(upload, "read") and getattr(upload, "filename", ""):
        if app.distribution_rights != DistributionRights.OWN.value:
            return flash_and_redirect(
                auth,
                db,
                f"/admin/apps/{app.id}",
                "Для этого приложения загрузка файлов запрещена: подтвердите право распространения.",
                "error",
            )
        try:
            result = await receive_package(
                upload, db=db, storage=storage, settings=settings, store=store, user=admin
            )
        except (UploadError, PackageError) as exc:
            db.rollback()
            return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", str(exc), "error")
        artifact = result.artifact
        audit_record(
            db,
            action="artifact.uploaded",
            actor=admin,
            entity_type="artifact",
            entity_id=artifact.id,
            details={
                "filename": artifact.filename,
                "size": artifact.size,
                "sha256": artifact.sha256,
                "deduplicated": result.deduplicated,
                "purpose": "version",
            },
            **_audit_ctx(request, settings),
        )
    elif artifact_id:
        artifact = db.get(Artifact, artifact_id)
        if artifact is None or artifact.kind not in {ArtifactKind.PACKAGE.value, ArtifactKind.CLIENT.value}:
            return flash_and_redirect(auth, db, f"/admin/apps/{app.id}", "Выбранный файл не найден.", "error")

    release_date = _parse_date(str(form.get("release_date") or ""))
    version = Version(
        app_id=app.id,
        version=version_text,
        status=VersionStatus.PENDING_REVIEW.value if artifact else VersionStatus.DRAFT.value,
        artifact_id=artifact.id if artifact else None,
        changelog=str(form.get("changelog") or "").strip()[:5000],
        release_date=release_date,
        supported_windows=_multi(form, "supported_windows", WINDOWS_VERSIONS),
        architectures=_multi(form, "architectures", ARCHITECTURES),
        notes=str(form.get("notes") or "").strip()[:2000],
        created_by=admin.id,
    )
    db.add(version)
    db.flush()
    app.updated_at = utcnow()
    audit_record(
        db,
        action="version.created",
        actor=admin,
        entity_type="version",
        entity_id=version.id,
        details={
            "app_id": app.id,
            "version": version.version,
            "artifact_id": version.artifact_id,
            "sha256": artifact.sha256 if artifact else None,
        },
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", "Версия создана.")


def _parse_date(raw: str) -> date | None:
    value = (raw or "").strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise CatalogError("Некорректная дата выпуска") from exc


def _get_version_or_404(db: OrmSession, version_id: str) -> Version:
    version = db.get(Version, version_id)
    if version is None:
        raise HTTPException(status_code=404)
    return version


@router.get("/versions/{version_id}", response_class=HTMLResponse)
def version_detail(
    version_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    version = _get_version_or_404(db, version_id)
    app = db.get(App, version.app_id)
    previous = previous_version(db, version)
    return render(
        request,
        "admin/version_detail.html",
        {
            "version": version,
            "app": app,
            "previous": previous,
            "comparison": compare_versions(version, previous),
            "windows_versions": WINDOWS_VERSIONS,
            "architectures": ARCHITECTURES,
            "require_clean_av": store.get(db, "publishing.require_clean_av"),
            "av_configured": settings.av_configured,
        },
        auth=auth,
        db=db,
    )


@router.post("/versions/{version_id}/edit")
async def version_edit(
    version_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    version = _get_version_or_404(db, version_id)
    try:
        release_date = _parse_date(str(form.get("release_date") or ""))
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", str(exc), "error")
    version.changelog = str(form.get("changelog") or "").strip()[:5000]
    version.release_date = release_date
    version.supported_windows = _multi(form, "supported_windows", WINDOWS_VERSIONS)
    version.architectures = _multi(form, "architectures", ARCHITECTURES)
    version.notes = str(form.get("notes") or "").strip()[:2000]
    version.updated_at = utcnow()
    audit_record(
        db,
        action="version.updated",
        actor=admin,
        entity_type="version",
        entity_id=version.id,
        details={"version": version.version},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", "Версия обновлена.")


@router.post("/versions/{version_id}/publish")
async def version_publish(
    version_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    version = _get_version_or_404(db, version_id)
    try:
        publish_version(
            db,
            version=version,
            actor=admin,
            settings=settings,
            store=store,
            storage=storage,
            acknowledge_no_av=_checkbox(form, "ack_no_av"),
        )
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", str(exc), "error")
    audit_record(
        db,
        action="version.published",
        actor=admin,
        entity_type="version",
        entity_id=version.id,
        details={
            "app_id": version.app_id,
            "version": version.version,
            "sha256": version.artifact.sha256 if version.artifact else None,
            "av_status": version.artifact.av_status if version.artifact else None,
            "published_without_av": _checkbox(form, "ack_no_av"),
        },
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", "Версия опубликована.")


@router.post("/versions/{version_id}/unpublish")
async def version_unpublish(
    version_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    version = _get_version_or_404(db, version_id)
    unpublish_version(db, version)
    audit_record(
        db,
        action="version.unpublished",
        actor=admin,
        entity_type="version",
        entity_id=version.id,
        details={"app_id": version.app_id, "version": version.version},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", "Версия снята с публикации.")


@router.post("/versions/{version_id}/delete")
async def version_delete(
    version_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    version = _get_version_or_404(db, version_id)
    app_id = version.app_id
    if str(form.get("confirm") or "").strip() != version.version:
        return flash_and_redirect(
            auth, db, f"/admin/versions/{version.id}", "Введите номер версии для подтверждения.", "error"
        )
    try:
        delete_version(db, version, storage)
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", str(exc), "error")
    audit_record(
        db,
        action="version.deleted",
        actor=admin,
        entity_type="version",
        entity_id=version_id,
        details={"app_id": app_id},
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/apps/{app_id}", "Версия удалена.")


@router.post("/versions/{version_id}/scan")
async def version_scan(
    version_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    version = _get_version_or_404(db, version_id)
    artifact = version.artifact
    if artifact is None:
        return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", "У версии нет файла.", "error")
    if not settings.av_configured:
        return flash_and_redirect(
            auth,
            db,
            f"/admin/versions/{version.id}",
            "Антивирусный сканер не настроен: проверка не выполняется.",
            "error",
        )
    if not worker_alive(db):
        return flash_and_redirect(
            auth,
            db,
            f"/admin/versions/{version.id}",
            "Фоновый обработчик не запущен: задача останется в очереди.",
            "error",
        )
    artifact.av_status = AvStatus.PENDING.value
    enqueue(db, JobKind.SCAN_ARTIFACT.value, {"artifact_id": artifact.id}, created_by=admin, max_attempts=2)
    audit_record(
        db,
        action="artifact.scan_requested",
        actor=admin,
        entity_type="artifact",
        entity_id=artifact.id,
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", "Сканирование поставлено в очередь.")


@router.get("/artifacts/{artifact_id}", response_class=HTMLResponse)
def artifact_detail(
    artifact_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    artifact = db.get(Artifact, artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404)
    versions = list(db.execute(select(Version).where(Version.artifact_id == artifact.id)).scalars())
    return render(
        request,
        "admin/artifact_detail.html",
        {"artifact": artifact, "versions": versions, "av_configured": settings.av_configured},
        auth=auth,
        db=db,
    )


# --- Сборки ---


@router.get("/builds", response_class=HTMLResponse)
def builds_list(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    builds = list(db.execute(select(BuildJob).order_by(BuildJob.created_at.desc()).limit(100)).scalars())
    apps = list(db.execute(select(App).order_by(App.name)).scalars())
    return render(
        request,
        "admin/builds.html",
        {
            "builds": builds,
            "apps": apps,
            "app_by_id": {app.id: app for app in apps},
            "ci_configured": settings.ci_configured,
            "ci_provider": settings.ci_provider_name,
            "auto_publish": store.get(db, "publishing.auto_publish_ci"),
            "worker_alive": worker_alive(db),
        },
        auth=auth,
        db=db,
    )


@router.post("/builds/new")
async def build_create(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    if not settings.ci_configured:
        return flash_and_redirect(
            auth, db, "/admin/builds", "Сборка не подключена: настройте CI_WEBHOOK_URL и секреты.", "error"
        )
    app = db.get(App, str(form.get("app_id") or ""))
    version_text = str(form.get("version") or "").strip()[:60]
    result_filename = str(form.get("result_filename") or "").strip()[:160]
    if app is None or not version_text or not result_filename:
        return flash_and_redirect(
            auth, db, "/admin/builds", "Укажите приложение, версию и имя результата.", "error"
        )
    if app.distribution_rights != DistributionRights.OWN.value or app.rights_confirmed_at is None:
        return flash_and_redirect(
            auth,
            db,
            "/admin/builds",
            "Сначала подтвердите право распространения в карточке приложения.",
            "error",
        )
    if db.execute(
        select(Version.id).where(Version.app_id == app.id, Version.version == version_text)
    ).first():
        return flash_and_redirect(auth, db, "/admin/builds", "Такая версия уже существует.", "error")
    upload = form.get("source")
    if upload is None or not hasattr(upload, "read") or not getattr(upload, "filename", ""):
        return flash_and_redirect(auth, db, "/admin/builds", "Прикрепите ZIP-архив исходников.", "error")
    try:
        result = await receive_source(upload, db=db, storage=storage, settings=settings, user=admin)
    except (UploadError, PackageError) as exc:
        db.rollback()
        return flash_and_redirect(auth, db, "/admin/builds", str(exc), "error")

    auto_publish = _checkbox(form, "auto_publish") and auth.is_owner
    build = BuildJob(
        app_id=app.id,
        version=version_text,
        status=BuildStatus.QUEUED.value,
        source_artifact_id=result.artifact.id,
        result_filename=result_filename,
        requested_by=admin.id,
        auto_publish=auto_publish,
    )
    db.add(build)
    db.flush()
    enqueue(db, JobKind.TRIGGER_BUILD.value, {"build_id": build.id}, created_by=admin)
    audit_record(
        db,
        action="build.created",
        actor=admin,
        entity_type="build",
        entity_id=build.id,
        details={
            "app_id": app.id,
            "version": version_text,
            "source_sha256": result.artifact.sha256,
            "source_size": result.artifact.size,
            "auto_publish": auto_publish,
        },
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(
        auth,
        db,
        f"/admin/builds/{build.id}",
        "Сборка поставлена в очередь. Задание отправит фоновый обработчик.",
    )


@router.get("/builds/{build_id}", response_class=HTMLResponse)
def build_detail(
    build_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    build = db.get(BuildJob, build_id)
    if build is None:
        raise HTTPException(status_code=404)
    app = db.get(App, build.app_id)
    return render(
        request,
        "admin/build_detail.html",
        {
            "build": build,
            "app": app,
            "worker_alive": worker_alive(db),
            "ci_configured": settings.ci_configured,
        },
        auth=auth,
        db=db,
    )


@router.post("/builds/{build_id}/retry")
async def build_retry(
    build_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    build = db.get(BuildJob, build_id)
    if build is None:
        raise HTTPException(status_code=404)
    if build.status != BuildStatus.FAILED.value:
        return flash_and_redirect(
            auth, db, f"/admin/builds/{build.id}", "Повторить можно только неудачную сборку.", "error"
        )
    if build.source_artifact is None or build.source_artifact.state == ArtifactState.DELETED.value:
        return flash_and_redirect(
            auth,
            db,
            f"/admin/builds/{build.id}",
            "Исходники удалены после сборки. Загрузите архив заново.",
            "error",
        )
    build.status = BuildStatus.QUEUED.value
    build.ci_message = ""
    build.finished_at = None
    enqueue(db, JobKind.TRIGGER_BUILD.value, {"build_id": build.id}, created_by=admin)
    audit_record(
        db,
        action="build.retried",
        actor=admin,
        entity_type="build",
        entity_id=build.id,
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/builds/{build.id}", "Сборка отправлена повторно.")


@router.post("/builds/{build_id}/publish")
async def build_publish(
    build_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    build = db.get(BuildJob, build_id)
    if build is None:
        raise HTTPException(status_code=404)
    artifact = build.result_artifact
    if build.status != BuildStatus.PENDING_REVIEW.value or artifact is None:
        return flash_and_redirect(
            auth, db, f"/admin/builds/{build.id}", "Сборка не ожидает проверки.", "error"
        )
    version = db.execute(
        select(Version).where(Version.app_id == build.app_id, Version.version == build.version)
    ).scalar_one_or_none()
    if version is None:
        version = Version(
            app_id=build.app_id,
            version=build.version,
            status=VersionStatus.PENDING_REVIEW.value,
            artifact_id=artifact.id,
            changelog=str(form.get("changelog") or "").strip()[:5000] or "Сборка из CI",
            created_by=admin.id,
        )
        db.add(version)
        db.flush()
    try:
        publish_version(
            db,
            version=version,
            actor=admin,
            settings=settings,
            store=store,
            storage=storage,
            acknowledge_no_av=_checkbox(form, "ack_no_av"),
        )
    except CatalogError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, f"/admin/builds/{build.id}", str(exc), "error")
    build.status = BuildStatus.PUBLISHED.value
    audit_record(
        db,
        action="build.published",
        actor=admin,
        entity_type="build",
        entity_id=build.id,
        details={
            "version_id": version.id,
            "sha256": artifact.sha256,
            "published_without_av": _checkbox(form, "ack_no_av"),
        },
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/versions/{version.id}", "Результат сборки опубликован.")


@router.post("/builds/{build_id}/delete")
async def build_delete(
    build_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    build = db.get(BuildJob, build_id)
    if build is None:
        raise HTTPException(status_code=404)
    if build.status in {BuildStatus.QUEUED.value, BuildStatus.BUILDING.value, BuildStatus.PUBLISHED.value}:
        return flash_and_redirect(
            auth,
            db,
            f"/admin/builds/{build.id}",
            "Удалить можно только завершённую неопубликованную сборку.",
            "error",
        )
    source = build.source_artifact
    result = build.result_artifact
    db.delete(build)
    db.flush()
    for artifact in (source, result):
        if artifact is None or artifact.state == ArtifactState.DELETED.value:
            continue
        used = db.execute(select(Version.id).where(Version.artifact_id == artifact.id).limit(1)).first()
        if used:
            continue
        storage.remove(artifact.storage_key)
        artifact.state = ArtifactState.DELETED.value
        artifact.deleted_reason = "Сборка удалена"
    audit_record(
        db,
        action="build.deleted",
        actor=admin,
        entity_type="build",
        entity_id=build_id,
        **_audit_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/builds", "Сборка удалена.")
