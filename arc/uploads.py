"""Приём загрузок: потоковая запись в карантин, SHA-256, проверка содержимого, дедупликация."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from arc.config import Settings
from arc.constants import ArtifactKind, ArtifactState, AvStatus
from arc.models import App, AppAsset, Artifact, User
from arc.packages import PackageError, inspect_package, validate_package_file
from arc.packages.inspect import EXTENSION_TYPES, inspect_zip
from arc.settings_store import SettingsStore
from arc.storage import (
    HashingWriter,
    InsufficientStorage,
    Storage,
    UploadTooLarge,
    file_extension,
    sanitize_filename,
)

CHUNK = 1024 * 1024
SOURCE_EXTENSIONS = (".zip",)

IMAGE_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".webp": (b"RIFF",),
    ".ico": (b"\x00\x00\x01\x00", b"\x00\x00\x02\x00"),
}
IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
}
MAX_ICON_BYTES = 2 * 1024 * 1024
MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024


class UploadError(ValueError):
    """Файл отклонён. Сообщение можно показать пользователю."""


@dataclass
class UploadResult:
    artifact: Artifact
    deduplicated: bool


def _effective_limits(settings: Settings, store: SettingsStore, db: Session) -> tuple[int, tuple[str, ...]]:
    max_bytes = int(store.get(db, "uploads.max_size_mb")) * 1024 * 1024
    max_bytes = min(max_bytes, settings.max_upload_bytes)
    allowed = tuple(store.get(db, "uploads.allowed_extensions"))
    return max_bytes, allowed


async def receive_package(
    upload: UploadFile,
    *,
    db: Session,
    storage: Storage,
    settings: Settings,
    store: SettingsStore,
    user: User | None,
    kind: str = ArtifactKind.PACKAGE.value,
    source: str = "upload",
) -> UploadResult:
    """Принимает готовый Windows-пакет (или установщик клиента) в карантин."""
    max_bytes, allowed = _effective_limits(settings, store, db)
    filename = sanitize_filename(upload.filename or "", fallback="package")
    ext = file_extension(filename)
    if ext not in allowed or ext not in EXTENSION_TYPES:
        raise UploadError("Недопустимый формат файла: " + ", ".join(allowed))

    declared = getattr(upload, "size", None)
    if isinstance(declared, int) and declared > max_bytes:
        raise UploadError(f"Файл превышает лимит {max_bytes // (1024 * 1024)} МБ")

    try:
        storage.check_space(declared if isinstance(declared, int) and declared > 0 else max_bytes)
    except InsufficientStorage as exc:
        raise UploadError(str(exc)) from exc

    artifact = Artifact(
        sha256="",
        size=0,
        filename=filename,
        kind=kind,
        state=ArtifactState.QUARANTINE.value,
        storage_key="",
        uploaded_by=user.id if user else None,
        source=source,
        av_status=AvStatus.NOT_CONFIGURED.value if not settings.av_configured else AvStatus.PENDING.value,
    )
    db.add(artifact)
    db.flush()
    artifact.storage_key = Storage.key_for_quarantine(artifact.id)
    db.flush()

    writer = HashingWriter(storage.path(artifact.storage_key), max_bytes)
    try:
        while True:
            chunk = await upload.read(CHUNK)
            if not chunk:
                break
            writer.write(chunk)
        sha256, size = writer.finish()
    except UploadTooLarge as exc:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise UploadError(f"Файл превышает лимит {max_bytes // (1024 * 1024)} МБ") from exc
    except OSError as exc:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise UploadError("Не удалось сохранить файл: недостаточно места или ошибка диска") from exc
    except Exception:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise

    path = storage.path(artifact.storage_key)
    try:
        detected = validate_package_file(path, filename, allowed)
    except PackageError as exc:
        storage.remove(artifact.storage_key)
        db.delete(artifact)
        db.flush()
        raise UploadError(str(exc)) from exc

    existing = _find_reusable(db, storage, sha256, kind)
    if existing is not None:
        storage.remove(artifact.storage_key)
        db.delete(artifact)
        db.flush()
        return UploadResult(artifact=existing, deduplicated=True)

    meta = inspect_package(path, filename)
    artifact.sha256 = sha256
    artifact.size = size
    artifact.detected_type = detected
    artifact.content_type = meta.content_type
    artifact.signature = meta.signature
    artifact.package_info = meta.to_dict()
    artifact.av_scanner = settings.av_scanner if settings.av_configured else None
    storage.invalidate_usage()
    db.flush()

    if settings.av_configured:
        from arc.jobs import enqueue

        enqueue(db, "scan_artifact", {"artifact_id": artifact.id}, created_by=user, max_attempts=2)
    return UploadResult(artifact=artifact, deduplicated=False)


async def receive_source(
    upload: UploadFile,
    *,
    db: Session,
    storage: Storage,
    settings: Settings,
    user: User,
) -> UploadResult:
    """Принимает архив исходных файлов для внешней сборки (не исполняется на сервере)."""
    max_bytes = settings.max_upload_bytes
    filename = sanitize_filename(upload.filename or "", fallback="source.zip")
    ext = file_extension(filename)
    if ext not in SOURCE_EXTENSIONS:
        raise UploadError("Исходники принимаются только в виде ZIP-архива")

    declared = getattr(upload, "size", None)
    if isinstance(declared, int) and declared > max_bytes:
        raise UploadError(f"Файл превышает лимит {max_bytes // (1024 * 1024)} МБ")
    try:
        storage.check_space(declared if isinstance(declared, int) and declared > 0 else max_bytes)
    except InsufficientStorage as exc:
        raise UploadError(str(exc)) from exc

    artifact = Artifact(
        sha256="",
        size=0,
        filename=filename,
        kind=ArtifactKind.SOURCE.value,
        state=ArtifactState.PRIVATE.value,
        storage_key="",
        uploaded_by=user.id,
        source="upload",
        av_status=AvStatus.NOT_CONFIGURED.value,
    )
    db.add(artifact)
    db.flush()
    artifact.storage_key = Storage.key_for_source(artifact.id)
    db.flush()

    writer = HashingWriter(storage.path(artifact.storage_key), max_bytes)
    try:
        while True:
            chunk = await upload.read(CHUNK)
            if not chunk:
                break
            writer.write(chunk)
        sha256, size = writer.finish()
    except UploadTooLarge as exc:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise UploadError(f"Файл превышает лимит {max_bytes // (1024 * 1024)} МБ") from exc
    except Exception:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise

    path = storage.path(artifact.storage_key)
    try:
        inspect_zip(path)
    except PackageError as exc:
        storage.remove(artifact.storage_key)
        db.delete(artifact)
        db.flush()
        raise UploadError(str(exc)) from exc

    existing = _find_reusable(db, storage, sha256, ArtifactKind.SOURCE.value)
    if existing is not None:
        storage.remove(artifact.storage_key)
        db.delete(artifact)
        db.flush()
        return UploadResult(artifact=existing, deduplicated=True)

    artifact.sha256 = sha256
    artifact.size = size
    artifact.detected_type = "zip"
    artifact.content_type = "application/zip"
    storage.invalidate_usage()
    db.flush()
    return UploadResult(artifact=artifact, deduplicated=False)


def _find_reusable(db: Session, storage: Storage, sha256: str, kind: str) -> Artifact | None:
    """Ищет уже принятый файл с тем же SHA-256 (дедупликация по содержимому)."""
    stmt = (
        select(Artifact)
        .where(
            Artifact.sha256 == sha256,
            Artifact.kind == kind,
            Artifact.state.in_(
                [ArtifactState.QUARANTINE.value, ArtifactState.PUBLIC.value, ArtifactState.PRIVATE.value]
            ),
        )
        .order_by(Artifact.created_at)
    )
    for candidate in db.execute(stmt).scalars():
        if storage.exists(candidate.storage_key):
            return candidate
    return None


async def receive_image(
    upload: UploadFile,
    *,
    db: Session,
    storage: Storage,
    app: App,
    user: User,
    asset_kind: str,
) -> AppAsset:
    """Принимает иконку или скриншот. Проверяет сигнатуру файла, SVG запрещён."""
    max_bytes = MAX_ICON_BYTES if asset_kind == "icon" else MAX_SCREENSHOT_BYTES
    filename = sanitize_filename(upload.filename or "", fallback="image")
    ext = file_extension(filename)
    if ext not in IMAGE_SIGNATURES:
        raise UploadError("Допустимы изображения PNG, JPEG, WebP и ICO")

    declared = getattr(upload, "size", None)
    if isinstance(declared, int) and declared > max_bytes:
        raise UploadError(f"Изображение превышает лимит {max_bytes // (1024 * 1024)} МБ")

    tmp_key = f"tmp/asset-{user.id}-{re.sub(r'[^a-zA-Z0-9]', '', filename)[:40]}"
    writer = HashingWriter(storage.path(tmp_key), max_bytes, exclusive=False)
    try:
        while True:
            chunk = await upload.read(CHUNK)
            if not chunk:
                break
            writer.write(chunk)
        sha256, size = writer.finish()
    except UploadTooLarge as exc:
        writer.abort()
        raise UploadError(f"Изображение превышает лимит {max_bytes // (1024 * 1024)} МБ") from exc
    except Exception:
        writer.abort()
        raise

    path = storage.path(tmp_key)
    try:
        _validate_image(path, ext)
        key = Storage.key_for_asset(sha256, ext)
        if storage.exists(key):
            storage.remove(tmp_key)
        else:
            storage.move(tmp_key, key)
    except UploadError:
        storage.remove(tmp_key)
        raise
    storage.invalidate_usage()

    asset = AppAsset(
        app_id=app.id,
        kind=asset_kind,
        filename=filename,
        mime=IMAGE_MIME.get(ext, "application/octet-stream"),
        size=size,
        sha256=sha256,
        storage_key=key,
        created_by=user.id,
    )
    db.add(asset)
    db.flush()
    if asset_kind == "icon":
        app.icon_asset_id = asset.id
        db.flush()
    return asset


def _validate_image(path: Path, ext: str) -> None:
    signatures = IMAGE_SIGNATURES.get(ext, ())
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError as exc:
        raise UploadError("Не удалось прочитать изображение") from exc
    if not any(head.startswith(sig) for sig in signatures):
        raise UploadError("Содержимое файла не соответствует формату изображения")
    if ext == ".webp" and head[8:12] != b"WEBP":
        raise UploadError("Содержимое файла не соответствует формату WebP")


def delete_asset(db: Session, storage: Storage, asset: AppAsset) -> None:
    others = db.execute(
        select(AppAsset.id).where(AppAsset.storage_key == asset.storage_key, AppAsset.id != asset.id).limit(1)
    ).first()
    if not others:
        storage.remove(asset.storage_key)
    db.delete(asset)
    db.flush()


def artifact_summary(artifact: Artifact) -> dict[str, Any]:
    signature = artifact.signature or {}
    return {
        "id": artifact.id,
        "filename": artifact.filename,
        "size": artifact.size,
        "sha256": artifact.sha256,
        "state": artifact.state,
        "av_status": artifact.av_status,
        "signature_present": bool(signature.get("present")),
        "signature_verified": signature.get("verified"),
        "signer": signature.get("signer", ""),
    }
