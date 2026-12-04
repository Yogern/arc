"""Передача любых файлов: API для клиента, публичная страница и скачивание.

Файлы не проходят проверку формата: передать можно любой файл любого вида.
Публичные файлы видны всем и скачиваются без регистрации; закрытые — только
загрузившему устройству и администраторам.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session as OrmSession

from arc.config import Settings
from arc.deps import Auth, get_auth, get_db, get_settings, get_storage, get_store
from arc.devices import authenticate
from arc.downloads import serve_file
from arc.files import (
    FileTransferError,
    active_files,
    delete_shared_file,
    file_payload,
    receive_shared_file,
)
from arc.models import Device, SharedFile
from arc.netutil import client_ip
from arc.ratelimit import hit
from arc.routers.api import is_admin_request
from arc.settings_store import SettingsStore
from arc.storage import Storage
from arc.templating import render

router = APIRouter(include_in_schema=False)


def _rate_limit(
    db: OrmSession, request: Request, settings: Settings, key: str, limit: int, window: int
) -> None:
    if is_admin_request(request):
        return
    result = hit(db, f"files:{key}:{client_ip(request, settings)}", limit, window)
    if not result.allowed:
        db.commit()
        raise HTTPException(
            status_code=429,
            detail="Слишком много запросов. Повторите через минуту.",
            headers={"Retry-After": str(result.retry_after)},
        )


def optional_device(request: Request, db: Annotated[OrmSession, Depends(get_db)]) -> Device | None:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    return authenticate(db, header[7:].strip())


def require_device(request: Request, db: Annotated[OrmSession, Depends(get_db)]) -> Device:
    device = optional_device(request, db)
    if device is None:
        raise HTTPException(status_code=401, detail="Требуется токен устройства")
    return device


def _get_file_or_404(db: OrmSession, file_id: str) -> SharedFile:
    record = db.get(SharedFile, file_id)
    if record is None or record.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Файл не найден или удалён")
    return record


def _may_view(record: SharedFile, device: Device | None, auth: Auth) -> bool:
    if record.is_public or auth.is_admin:
        return True
    return device is not None and record.uploaded_by_device_id == device.id


# --- API ---


@router.post("/api/v1/files", status_code=201)
async def upload_file(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
    device: Annotated[Device, Depends(require_device)],
    file: Annotated[UploadFile, File()],
    title: Annotated[str, Form()] = "",
    public: Annotated[bool, Form()] = True,
) -> dict[str, Any]:
    """Принимает файл любого типа от устройства (гостевая регистрация подходит)."""
    _rate_limit(db, request, settings, "upload", 60, 60)
    try:
        record = await receive_shared_file(
            file,
            db=db,
            storage=storage,
            settings=settings,
            store=store,
            device=device,
            title=title,
            is_public=public,
        )
    except FileTransferError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    payload = file_payload(record, settings)
    payload["mine"] = True
    return payload


@router.get("/api/v1/files")
def list_files(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    device: Annotated[Device | None, Depends(optional_device)],
    limit: int = Query(200, ge=1, le=1000),
) -> dict[str, Any]:
    """Список общих файлов: публичные видны всем, свои — по токену устройства."""
    _rate_limit(db, request, settings, "list", 120, 60)
    items = []
    for record in active_files(db, limit=limit):
        if not record.is_public and (device is None or record.uploaded_by_device_id != device.id):
            continue
        payload = file_payload(record, settings)
        payload["mine"] = device is not None and record.uploaded_by_device_id == device.id
        items.append(payload)
    db.commit()
    return {"items": items}


@router.get("/api/v1/files/{file_id}")
def file_info(
    file_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    device: Annotated[Device | None, Depends(optional_device)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> dict[str, Any]:
    record = _get_file_or_404(db, file_id)
    if not _may_view(record, device, auth):
        raise HTTPException(status_code=403, detail="Файл закрыт для скачивания")
    db.commit()
    return file_payload(record, settings)


@router.delete("/api/v1/files/{file_id}")
def remove_file(
    file_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    device: Annotated[Device | None, Depends(optional_device)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> dict[str, Any]:
    """Удалить файл может загрузившее устройство или администратор."""
    record = _get_file_or_404(db, file_id)
    own = device is not None and record.uploaded_by_device_id == device.id
    if not own and not auth.is_admin:
        raise HTTPException(status_code=403, detail="Удалить файл может только отправитель или администратор")
    delete_shared_file(db, storage, record, actor=auth.user if auth.is_admin else None, device=device)
    db.commit()
    return {"ok": True}


# --- Скачивание и страница ---


@router.api_route("/f/{file_id}/{filename}", methods=["GET", "HEAD"])
def download_file(
    file_id: str,
    filename: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
    device: Annotated[Device | None, Depends(optional_device)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> Response:
    """Скачивание общего файла. Публичные файлы доступны без регистрации."""
    record = _get_file_or_404(db, file_id)
    if not _may_view(record, device, auth):
        raise HTTPException(status_code=403, detail="Файл закрыт для скачивания")
    if not storage.exists(record.storage_key):
        raise HTTPException(status_code=404, detail="Файл не найден на сервере")
    if request.method == "GET":
        _rate_limit(db, request, settings, "download", 240, 60)
        record.downloads += 1
    db.commit()
    return serve_file(
        request,
        storage.path(record.storage_key),
        settings=settings,
        filename=record.filename,
        content_type=record.content_type or "application/octet-stream",
        etag=record.sha256 or record.id,
        cache_seconds=0,
        storage_key=record.storage_key,
        immutable=False,
    )


@router.get("/files", response_class=HTMLResponse)
def files_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    """Публичная страница общих файлов."""
    items = active_files(db, limit=200, public_only=True)
    db.commit()
    return render(
        request,
        "public/files.html",
        {"files": items, "download_url": lambda record: file_payload(record, settings)["download_url"]},
        auth=auth,
        db=db,
    )
