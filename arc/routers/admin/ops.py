"""Админ-панель: аудит, резервные копии, настройки, интеграции, очередь задач."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession

from arc import audit as audit_service
from arc.audit import record as audit_record
from arc.backup import delete_backup, list_backups, manifest_name, preview_restore, verify_backup
from arc.config import Settings
from arc.constants import JobKind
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
)
from arc.downloads import serve_file
from arc.integrations import ci as ci_integration
from arc.integrations import google_drive as gdrive
from arc.jobs import enqueue, last_worker_seen, queue_stats, worker_alive
from arc.models import AuditLog, Backup, Job, User, utcnow
from arc.netutil import client_ip, user_agent
from arc.routers.auth import flash_and_redirect
from arc.settings_store import SettingsStore
from arc.storage import Storage
from arc.templating import render

router = APIRouter(prefix="/admin", include_in_schema=False)

RESTORE_PHRASE = "ВОССТАНОВИТЬ"
PAGE_SIZE = 50


def _ctx(request: Request, settings: Settings) -> dict[str, Any]:
    return {"ip": client_ip(request, settings), "user_agent": user_agent(request)}


# --- Аудит ---


def _audit_query(
    db: OrmSession,
    action: str,
    actor: str,
    entity_type: str,
    date_from: str,
    date_to: str,
):  # type: ignore[no-untyped-def]
    stmt = select(AuditLog)
    if action.strip():
        stmt = stmt.where(AuditLog.action.ilike(f"{action.strip()}%"))
    if actor.strip():
        stmt = stmt.where(AuditLog.actor_email.ilike(f"%{actor.strip()}%"))
    if entity_type.strip():
        stmt = stmt.where(AuditLog.entity_type == entity_type.strip())
    start = _parse_date(date_from)
    end = _parse_date(date_to)
    if start:
        stmt = stmt.where(AuditLog.created_at >= start)
    if end:
        stmt = stmt.where(AuditLog.created_at < end + timedelta(days=1))
    return stmt


def _parse_date(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=utcnow().tzinfo) if value else None
    except ValueError:
        return None


@router.get("/audit", response_class=HTMLResponse)
def audit_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
    action: str = Query("", max_length=80),
    actor: str = Query("", max_length=254),
    entity_type: str = Query("", max_length=50),
    date_from: str = Query("", max_length=10),
    date_to: str = Query("", max_length=10),
    page: int = Query(1, ge=1, le=10_000),
) -> HTMLResponse:
    stmt = _audit_query(db, action, actor, entity_type, date_from, date_to)
    total = int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one())
    entries = list(
        db.execute(
            stmt.order_by(AuditLog.seq.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)
        ).scalars()
    )
    filters = {
        "action": action,
        "actor": actor,
        "entity_type": entity_type,
        "date_from": date_from,
        "date_to": date_to,
    }

    def page_link(target: int) -> str:
        query = {key: value for key, value in filters.items() if value}
        query["page"] = str(target)
        return "/admin/audit?" + urlencode(query)

    return render(
        request,
        "admin/audit.html",
        {
            "entries": entries,
            "total": total,
            "page": page,
            "pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            "filters": filters,
            "page_link": page_link,
        },
        auth=auth,
        db=db,
    )


@router.post("/audit/verify")
async def audit_verify(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    ok, checked, message = audit_service.verify_chain(db)
    return flash_and_redirect(
        auth, db, "/admin/audit", f"{message}. Проверено записей: {checked}.", "success" if ok else "error"
    )


@router.get("/audit/export")
def audit_export(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    action: str = Query("", max_length=80),
    actor: str = Query("", max_length=254),
    entity_type: str = Query("", max_length=50),
    date_from: str = Query("", max_length=10),
    date_to: str = Query("", max_length=10),
) -> Response:
    import json

    stmt = (
        _audit_query(db, action, actor, entity_type, date_from, date_to)
        .order_by(AuditLog.seq.desc())
        .limit(20_000)
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "seq",
            "created_at",
            "actor_email",
            "action",
            "entity_type",
            "entity_id",
            "ip",
            "details",
            "entry_hash",
        ]
    )
    for entry in db.execute(stmt).scalars():
        writer.writerow(
            [
                entry.seq,
                entry.created_at.isoformat(),
                _csv_safe(entry.actor_email or ""),
                _csv_safe(entry.action),
                _csv_safe(entry.entity_type),
                _csv_safe(entry.entity_id),
                _csv_safe(entry.ip or ""),
                _csv_safe(json.dumps(entry.details or {}, ensure_ascii=False)),
                entry.entry_hash,
            ]
        )
    audit_record(
        db,
        action="audit.exported",
        actor=admin,
        entity_type="audit",
        details={"rows": "see file"},
        **_ctx(request, settings),
    )
    db.commit()
    return Response(
        buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="arc-audit-{utcnow().strftime("%Y%m%d-%H%M%S")}.csv"',
            "Cache-Control": "no-store",
        },
    )


def _csv_safe(value: str) -> str:
    """Защита от CSV-инъекций при открытии файла в табличном редакторе."""
    if value and value[0] in "=+-@\t\r":
        return "'" + value
    return value


# --- Резервные копии ---


@router.get("/backups", response_class=HTMLResponse)
def backups_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    return render(
        request,
        "admin/backups.html",
        {
            "backups": list_backups(db),
            "drive": gdrive.status(db, settings),
            "worker_alive": worker_alive(db),
            "schedule": store.get(db, "backups.schedule"),
            "retention": store.get(db, "backups.retention_count"),
            "include_users": store.get(db, "backups.include_users"),
            "encryption_ready": settings.backup_key_bytes is not None,
        },
        auth=auth,
        db=db,
    )


@router.post("/backups/new")
async def backup_create(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    if not worker_alive(db):
        return flash_and_redirect(
            auth,
            db,
            "/admin/backups",
            "Фоновый обработчик не запущен: резервная копия не может быть создана. Запустите python -m arc.worker.",
            "error",
        )
    upload = str(form.get("upload") or "") in {"on", "1", "true", "да"}
    job = enqueue(
        db,
        JobKind.CREATE_BACKUP.value,
        {"kind": "manual", "upload": upload, "created_by": admin.id},
        created_by=admin,
    )
    audit_record(
        db,
        action="backup.requested",
        actor=admin,
        entity_type="job",
        entity_id=job.id,
        details={"upload": upload},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/backups", "Резервная копия поставлена в очередь.")


def _get_backup_or_404(db: OrmSession, backup_id: str) -> Backup:
    backup = db.get(Backup, backup_id)
    if backup is None or backup.deleted_at is not None:
        raise HTTPException(status_code=404)
    return backup


@router.get("/backups/{backup_id}", response_class=HTMLResponse)
def backup_detail(
    backup_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    backup = _get_backup_or_404(db, backup_id)
    return render(
        request,
        "admin/backup_detail.html",
        {
            "backup": backup,
            "manifest_name": manifest_name(backup),
            "drive": gdrive.status(db, settings),
            "worker_alive": worker_alive(db),
            "restore_phrase": RESTORE_PHRASE,
        },
        auth=auth,
        db=db,
    )


@router.post("/backups/{backup_id}/verify")
async def backup_verify(
    backup_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    backup = _get_backup_or_404(db, backup_id)
    result = verify_backup(db, backup, storage=storage, settings=settings)
    audit_record(
        db,
        action="backup.verified",
        actor=admin,
        entity_type="backup",
        entity_id=backup.id,
        details={"ok": result.ok},
        **_ctx(request, settings),
    )
    return flash_and_redirect(
        auth, db, f"/admin/backups/{backup.id}", result.message, "success" if result.ok else "error"
    )


@router.post("/backups/{backup_id}/restore-preview")
async def backup_restore_preview(
    backup_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    backup = _get_backup_or_404(db, backup_id)
    result = verify_backup(db, backup, storage=storage, settings=settings)
    if not result.ok or result.payload is None:
        return flash_and_redirect(auth, db, f"/admin/backups/{backup.id}", result.message, "error")
    preview = preview_restore(db, result.payload, storage)
    return render(
        request,
        "admin/backup_restore.html",
        {
            "backup": backup,
            "preview": preview,
            "manifest": result.manifest,
            "restore_phrase": RESTORE_PHRASE,
            "worker_alive": worker_alive(db),
        },
        auth=auth,
        db=db,
    )


@router.post("/backups/{backup_id}/restore")
async def backup_restore(
    backup_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    backup = _get_backup_or_404(db, backup_id)
    if str(form.get("confirm") or "").strip().upper() != RESTORE_PHRASE:
        return flash_and_redirect(
            auth,
            db,
            f"/admin/backups/{backup.id}",
            f"Введите слово {RESTORE_PHRASE} для подтверждения.",
            "error",
        )
    if not worker_alive(db):
        return flash_and_redirect(
            auth,
            db,
            f"/admin/backups/{backup.id}",
            "Фоновый обработчик не запущен: восстановление не выполнено.",
            "error",
        )
    job = enqueue(
        db,
        JobKind.RESTORE_BACKUP.value,
        {"backup_id": backup.id, "actor_id": admin.id},
        created_by=admin,
        max_attempts=1,
    )
    audit_record(
        db,
        action="backup.restore_requested",
        actor=admin,
        entity_type="backup",
        entity_id=backup.id,
        details={"job_id": job.id},
        **_ctx(request, settings),
    )
    return flash_and_redirect(
        auth,
        db,
        f"/admin/backups/{backup.id}",
        "Восстановление поставлено в очередь. Перед изменением данных worker создаст контрольную копию.",
        "info",
    )


@router.post("/backups/{backup_id}/delete")
async def backup_delete(
    backup_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    backup = _get_backup_or_404(db, backup_id)
    if backup.gdrive_file_id and gdrive.is_connected(db, settings):
        try:
            token = gdrive.get_access_token(db, settings)
            gdrive.delete_file(token, backup.gdrive_file_id)
            manifest_id = (backup.manifest or {}).get("gdrive_manifest_file_id")
            if manifest_id:
                gdrive.delete_file(token, manifest_id)
        except Exception as exc:  # noqa: BLE001 — локальная копия удаляется в любом случае
            logger_warning(str(exc))
    delete_backup(db, backup, storage)
    audit_record(
        db,
        action="backup.deleted",
        actor=admin,
        entity_type="backup",
        entity_id=backup.id,
        details={"size": backup.size, "gdrive": bool(backup.gdrive_file_id)},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/backups", "Резервная копия удалена.")


def logger_warning(message: str) -> None:
    import logging

    logging.getLogger("arc.admin").warning("Google Drive: %s", message)


@router.get("/backups/{backup_id}/download")
def backup_download(
    backup_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_owner)],
) -> Response:
    backup = _get_backup_or_404(db, backup_id)
    if not backup.storage_key or not storage.exists(backup.storage_key):
        raise HTTPException(status_code=404)
    audit_record(
        db,
        action="backup.downloaded",
        actor=admin,
        entity_type="backup",
        entity_id=backup.id,
        ip=client_ip(request, settings),
    )
    db.commit()
    return serve_file(
        request,
        storage.path(backup.storage_key),
        settings=settings,
        filename=backup.storage_key.rsplit("/", 1)[-1],
        content_type="application/octet-stream",
        etag=backup.sha256 or "backup",
        cache_seconds=0,
    )


# --- Настройки ---


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_owner)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    return render(request, "admin/settings.html", {"groups": store.groups(db)}, auth=auth, db=db)


@router.post("/settings")
async def settings_save(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_owner)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    errors: list[str] = []
    changed: dict[str, Any] = {}
    for key, defn in store.definitions.items():
        if defn.kind == "bool":
            raw: Any = key in form
        elif key not in form:
            errors.append(f"{defn.title}: значение не передано")
            continue
        else:
            raw = form.get(key)
        try:
            new_value = store.set(db, key, raw, admin)
        except ValueError as exc:
            errors.append(f"{defn.title}: {exc}")
            continue
        changed[key] = new_value
    if errors:
        db.rollback()
        store.invalidate()
        return flash_and_redirect(auth, db, "/admin/settings", " ".join(errors[:5]), "error")
    audit_record(
        db,
        action="settings.changed",
        actor=admin,
        entity_type="settings",
        details={"keys": sorted(changed)},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/settings", "Настройки сохранены.")


# --- Интеграции ---


@router.get("/integrations", response_class=HTMLResponse)
def integrations_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    return render(
        request,
        "admin/integrations.html",
        {
            "drive": gdrive.status(db, settings),
            "redirect_uri": settings.google_redirect_uri_effective,
            "scopes": gdrive.SCOPES,
            "ci": ci_integration.status(settings),
            "av": {
                "configured": settings.av_configured,
                "scanner": settings.av_scanner,
                "host": settings.clamav_host,
                "port": settings.clamav_port,
            },
            "smtp": {"configured": settings.smtp_configured, "host": settings.smtp_host},
            "worker_alive": worker_alive(db),
            "worker_seen": last_worker_seen(db),
            "backup_encryption_ready": settings.backup_key_bytes is not None,
        },
        auth=auth,
        db=db,
    )


@router.post("/integrations/google/connect")
async def google_connect(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    try:
        url = gdrive.start_oauth(db, settings, admin)
    except gdrive.DriveError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, "/admin/integrations", str(exc), "error")
    audit_record(
        db,
        action="integration.google_connect_started",
        actor=admin,
        entity_type="integration",
        **_ctx(request, settings),
    )
    db.commit()
    return RedirectResponse(url, status_code=303)


@router.get("/integrations/google/callback")
def google_callback(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    auth: Annotated[Auth, Depends(get_auth)],
    state: str = Query("", max_length=128),
    code: str = Query("", max_length=512),
    error: str = Query("", max_length=200),
) -> Response:
    if error:
        db.rollback()
        return flash_and_redirect(
            auth, db, "/admin/integrations", f"Google отклонил подключение: {error}", "error"
        )
    try:
        email = gdrive.finish_oauth(db, settings, state, code)
    except gdrive.DriveError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, "/admin/integrations", str(exc), "error")
    audit_record(
        db,
        action="integration.google_connected",
        actor=admin,
        entity_type="integration",
        details={"account": email},
        **_ctx(request, settings),
    )
    return flash_and_redirect(
        auth, db, "/admin/integrations", f"Google Drive подключён: {email or 'аккаунт не определён'}."
    )


@router.post("/integrations/google/disconnect")
async def google_disconnect(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    gdrive.disconnect(db)
    audit_record(
        db,
        action="integration.google_disconnected",
        actor=admin,
        entity_type="integration",
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/integrations", "Google Drive отключён, refresh token удалён.")


@router.post("/integrations/google/check")
async def google_check(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    ok, message = gdrive.check_connection(db, settings)
    audit_record(
        db,
        action="integration.google_checked",
        actor=admin,
        entity_type="integration",
        details={"ok": ok},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/integrations", message, "success" if ok else "error")


# --- Очередь задач ---


@router.get("/jobs", response_class=HTMLResponse)
def jobs_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    jobs = list(db.execute(select(Job).order_by(Job.created_at.desc()).limit(200)).scalars())
    return render(
        request,
        "admin/jobs.html",
        {
            "jobs": jobs,
            "queue": queue_stats(db),
            "worker_alive": worker_alive(db),
            "worker_seen": last_worker_seen(db),
        },
        auth=auth,
        db=db,
    )
