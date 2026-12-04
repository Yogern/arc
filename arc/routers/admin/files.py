"""Админ-панель: общие файлы (передача любых файлов)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session as OrmSession

from arc.config import Settings
from arc.deps import (
    Auth,
    get_auth,
    get_db,
    get_settings,
    get_storage,
    get_store,
    read_form,
    require_admin,
    require_writer,
)
from arc.files import (
    FileTransferError,
    active_files,
    delete_shared_file,
    file_limit_bytes,
    file_payload,
    limit_label,
    receive_shared_file,
)
from arc.models import SharedFile, User
from arc.routers.auth import flash_and_redirect
from arc.settings_store import SettingsStore
from arc.storage import Storage
from arc.templating import render

router = APIRouter(prefix="/admin", include_in_schema=False)


@router.get("/files", response_class=HTMLResponse)
def files_list(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    files = active_files(db, limit=500)
    limit = file_limit_bytes(db, store)
    db.commit()
    return render(
        request,
        "admin/files.html",
        {
            "files": files,
            "limit_label": limit_label(limit),
            "download_url": lambda record: file_payload(record, settings)["download_url"],
        },
        auth=auth,
        db=db,
    )


@router.post("/files/new")
async def file_create(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read") or not getattr(upload, "filename", ""):
        return flash_and_redirect(auth, db, "/admin/files", "Выберите файл.", "error")
    try:
        record = await receive_shared_file(
            upload,  # type: ignore[arg-type]
            db=db,
            storage=storage,
            settings=settings,
            store=store,
            user=admin,
            title=str(form.get("title") or ""),
            is_public=str(form.get("public") or "") in {"on", "1", "true", "да"},
        )
    except FileTransferError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, "/admin/files", str(exc), "error")
    db.commit()
    return flash_and_redirect(auth, db, "/admin/files", f"Файл «{record.filename}» загружен.")


@router.post("/files/{file_id}/delete")
def file_delete(
    file_id: str,
    db: Annotated[OrmSession, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> Response:
    record = db.get(SharedFile, file_id)
    if record is None or record.deleted_at is not None:
        raise HTTPException(status_code=404)
    delete_shared_file(db, storage, record, actor=admin)
    db.commit()
    return flash_and_redirect(auth, db, "/admin/files", "Файл удалён.")
