"""Передача любых файлов: приём без ограничений по типу, хранение и выдача.

В отличие от каталога приложений, здесь нет проверок формата: пользователь
передаёт любой файл любого вида. Ограничение по размеру задаётся настройкой
``files.max_size_mb`` (0 — без искусственного предела) и свободным местом на диске.
"""

from __future__ import annotations

import mimetypes
from typing import Any
from urllib.parse import quote

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from arc.audit import record as audit_record
from arc.config import Settings
from arc.models import Device, SharedFile, User, utcnow
from arc.settings_store import SettingsStore
from arc.storage import (
    HashingWriter,
    InsufficientStorage,
    Storage,
    UploadTooLarge,
    sanitize_filename,
)

CHUNK = 1024 * 1024
UNLIMITED = 1 << 40


class FileTransferError(ValueError):
    """Файл не принят. Сообщение можно показать пользователю."""


def file_limit_bytes(db: Session, store: SettingsStore) -> int:
    """Предел размера общего файла в байтах; 0 в настройках — без предела."""
    megabytes = int(store.get(db, "files.max_size_mb"))
    return megabytes * 1024 * 1024 if megabytes > 0 else UNLIMITED


def limit_label(limit_bytes: int) -> str:
    if limit_bytes >= UNLIMITED:
        return "без предела"
    return f"{limit_bytes // (1024 * 1024)} МБ"


async def receive_shared_file(
    upload: UploadFile,
    *,
    db: Session,
    storage: Storage,
    settings: Settings,
    store: SettingsStore,
    user: User | None = None,
    device: Device | None = None,
    title: str = "",
    is_public: bool = True,
) -> SharedFile:
    """Принимает файл любого типа и сохраняет его как общий файл."""
    filename = sanitize_filename(upload.filename or "", fallback="file")
    max_bytes = file_limit_bytes(db, store)
    declared = getattr(upload, "size", None)
    declared_size = declared if isinstance(declared, int) and declared > 0 else 0
    if declared_size > max_bytes:
        raise FileTransferError(f"Файл превышает лимит {limit_label(max_bytes)}")
    try:
        storage.check_space(declared_size)
    except InsufficientStorage as exc:
        raise FileTransferError(str(exc)) from exc

    record = SharedFile(
        filename=filename,
        title=(title or "").strip()[:200],
        is_public=is_public,
        uploaded_by_user_id=user.id if user else None,
        uploaded_by_device_id=device.id if device else None,
        storage_key="",
    )
    db.add(record)
    db.flush()
    record.storage_key = Storage.key_for_file(record.id)
    db.flush()

    writer = HashingWriter(storage.path(record.storage_key), max_bytes)
    try:
        while True:
            chunk = await upload.read(CHUNK)
            if not chunk:
                break
            writer.write(chunk)
        sha256, size = writer.finish()
    except UploadTooLarge as exc:
        writer.abort()
        db.delete(record)
        db.flush()
        raise FileTransferError(f"Файл превышает лимит {limit_label(max_bytes)}") from exc
    except OSError as exc:
        writer.abort()
        db.delete(record)
        db.flush()
        raise FileTransferError("Не удалось сохранить файл: недостаточно места или ошибка диска") from exc
    except Exception:
        writer.abort()
        db.delete(record)
        db.flush()
        raise

    record.sha256 = sha256
    record.size = size
    record.content_type = (mimetypes.guess_type(filename)[0] or "application/octet-stream")[:100]
    storage.invalidate_usage()
    db.flush()
    audit_record(
        db,
        action="file.shared",
        actor=user,
        entity_type="shared_file",
        entity_id=record.id,
        details={
            "filename": record.filename,
            "size": record.size,
            "sha256": record.sha256,
            "device_id": device.id if device else None,
        },
    )
    return record


def delete_shared_file(
    db: Session,
    storage: Storage,
    record: SharedFile,
    *,
    actor: User | None = None,
    device: Device | None = None,
) -> None:
    """Помечает файл удалённым и убирает его с диска."""
    if record.deleted_at is not None:
        return
    record.deleted_at = utcnow()
    record.deleted_by = actor.id if actor else None
    storage.remove(record.storage_key)
    storage.invalidate_usage()
    db.flush()
    audit_record(
        db,
        action="file.deleted",
        actor=actor,
        entity_type="shared_file",
        entity_id=record.id,
        details={
            "filename": record.filename,
            "by": "admin" if actor else ("device" if device else "system"),
        },
    )


def active_files(db: Session, *, limit: int = 200, public_only: bool = False) -> list[SharedFile]:
    stmt = select(SharedFile).where(SharedFile.deleted_at.is_(None))
    if public_only:
        stmt = stmt.where(SharedFile.is_public.is_(True))
    stmt = stmt.order_by(SharedFile.created_at.desc()).limit(max(1, min(limit, 1000)))
    return list(db.execute(stmt).scalars())


def file_download_url(record: SharedFile, settings: Settings) -> str:
    name = quote(record.filename, safe="")
    base = settings.public_download_base_url.rstrip("/")
    return f"{base}/f/{record.id}/{name}"


def file_payload(record: SharedFile, settings: Settings) -> dict[str, Any]:
    return {
        "id": record.id,
        "filename": record.filename,
        "title": record.title,
        "size": record.size,
        "sha256": record.sha256,
        "content_type": record.content_type,
        "download_url": file_download_url(record, settings),
        "created_at": record.created_at.isoformat(),
        "downloads": record.downloads,
        "public": record.is_public,
        "mine": False,
    }


__all__ = [
    "FileTransferError",
    "active_files",
    "delete_shared_file",
    "file_download_url",
    "file_limit_bytes",
    "file_payload",
    "limit_label",
    "receive_shared_file",
]
