"""Быстрый выпуск обновления приложения — одно действие администратора.

Публикация выполняется сразу, без карантина и обязательных проверок: владелец
каталога — источник истины. Подпись и антивирус остаются справочной информацией.
"""

from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from typing import BinaryIO

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from arc.audit import record as audit_record
from arc.catalog import CatalogError, publish_app, publish_version
from arc.config import Settings
from arc.constants import (
    AppStatus,
    ArtifactKind,
    ArtifactState,
    AvStatus,
    DistributionRights,
    VersionStatus,
)
from arc.models import App, Artifact, User, Version, utcnow
from arc.packages import PackageError
from arc.packages.inspect import inspect_package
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
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+\- ]{0,59}$")


def suggest_next_version(latest: str | None) -> str:
    """Следующая версия: увеличивает последний числовой компонент (`1.2.3` → `1.2.4`)."""
    if not latest:
        return "1.0.0"
    match = re.match(r"^(.*?)(\d+)(\D*)$", latest.strip())
    if not match:
        return f"{latest.strip()}-1"
    prefix, number, suffix = match.groups()
    return f"{prefix}{int(number) + 1}{suffix}"


def latest_version_text(db: Session, app: App) -> str | None:
    row = db.execute(
        select(Version.version).where(Version.app_id == app.id).order_by(Version.created_at.desc()).limit(1)
    ).scalar_one_or_none()
    return row


def _check_version(db: Session, app: App, version_text: str) -> str:
    value = (version_text or "").strip()[:60]
    if not value:
        raise CatalogError("Укажите номер версии")
    if not VERSION_RE.match(value):
        raise CatalogError("Номер версии: латинские буквы, цифры, точки, дефис или подчёркивание")
    if db.execute(select(Version.id).where(Version.app_id == app.id, Version.version == value)).first():
        raise CatalogError(f"Версия {value} у приложения «{app.name}» уже существует")
    return value


def _new_artifact(
    db: Session,
    storage: Storage,
    filename: str,
    actor: User | None,
    settings: Settings,
    declared_size: int,
) -> Artifact:
    try:
        storage.check_space(declared_size)
    except InsufficientStorage as exc:
        raise CatalogError(str(exc)) from exc
    artifact = Artifact(
        sha256="",
        size=0,
        filename=filename,
        kind=ArtifactKind.PACKAGE.value,
        state=ArtifactState.QUARANTINE.value,
        storage_key="",
        uploaded_by=actor.id if actor else None,
        source="upload",
        av_status=AvStatus.PENDING.value if settings.av_configured else AvStatus.NOT_CONFIGURED.value,
        av_scanner=settings.av_scanner if settings.av_configured else None,
    )
    db.add(artifact)
    db.flush()
    artifact.storage_key = Storage.key_for_quarantine(artifact.id)
    db.flush()
    return artifact


def _finish_artifact(
    db: Session,
    storage: Storage,
    artifact: Artifact,
    sha256: str,
    size: int,
    settings: Settings,
    actor: User | None,
) -> Artifact:
    """Заполняет метаданные, переиспользует совпадающий файл и запускает антивирус."""
    path = storage.path(artifact.storage_key)
    existing = (
        db.execute(
            select(Artifact).where(
                Artifact.sha256 == sha256,
                Artifact.kind == artifact.kind,
                Artifact.state.in_([ArtifactState.PUBLIC.value, ArtifactState.QUARANTINE.value]),
                Artifact.id != artifact.id,
            )
        )
        .scalars()
        .first()
    )
    if existing is not None and storage.exists(existing.storage_key):
        storage.remove(artifact.storage_key)
        db.delete(artifact)
        db.flush()
        return existing
    artifact.sha256 = sha256
    artifact.size = size
    artifact.content_type = (mimetypes.guess_type(artifact.filename)[0] or "application/octet-stream")[:100]
    try:
        meta = inspect_package(path, artifact.filename)
    except (PackageError, OSError, ValueError):
        meta = None
    if meta is not None:
        artifact.detected_type = meta.detected
        artifact.signature = meta.signature
        artifact.package_info = meta.to_dict()
        artifact.content_type = meta.content_type or artifact.content_type
    storage.invalidate_usage()
    db.flush()
    if settings.av_configured:
        from arc.jobs import enqueue

        enqueue(db, "scan_artifact", {"artifact_id": artifact.id}, created_by=actor, max_attempts=2)
    return artifact


def _publish(
    db: Session,
    app: App,
    version_text: str,
    artifact: Artifact,
    settings: Settings,
    store: SettingsStore,
    storage: Storage,
    actor: User | None,
    changelog: str,
) -> Version:
    version = Version(
        app_id=app.id,
        version=version_text,
        status=VersionStatus.PENDING_REVIEW.value,
        artifact_id=artifact.id,
        changelog=(changelog or "").strip()[:5000],
        created_by=actor.id if actor else None,
    )
    db.add(version)
    db.flush()
    # Владелец каталога — источник истины: право распространения подтверждается
    # самим фактом публикации, отдельное подтверждение не требуется.
    if app.distribution_rights != DistributionRights.OWN.value or app.rights_confirmed_at is None:
        app.distribution_rights = DistributionRights.OWN.value
        app.rights_confirmed_at = utcnow()
        app.rights_confirmed_by = actor.id if actor else None
        if not app.rights_note:
            app.rights_note = "Подтверждено владельцем при быстром выпуске обновления"
    publish_version(
        db,
        version=version,
        actor=actor,
        settings=settings,
        store=store,
        storage=storage,
        acknowledge_no_av=True,
        force=True,
    )
    if app.status != AppStatus.PUBLISHED.value:
        publish_app(db, app)
    audit_record(
        db,
        action="version.quick_release",
        actor=actor,
        entity_type="version",
        entity_id=version.id,
        details={
            "app_id": app.id,
            "slug": app.slug,
            "version": version.version,
            "artifact_id": artifact.id,
            "sha256": artifact.sha256,
            "size": artifact.size,
        },
    )
    return version


async def quick_release_upload(
    app: App,
    version_text: str,
    upload: UploadFile,
    *,
    db: Session,
    storage: Storage,
    settings: Settings,
    store: SettingsStore,
    actor: User | None,
    changelog: str = "",
) -> Version:
    """Выпускает обновление из загруженного файла: версия сразу публикуется."""
    version_text = _check_version(db, app, version_text)
    filename = sanitize_filename(upload.filename or "", fallback="package")
    declared = getattr(upload, "size", None)
    declared_size = declared if isinstance(declared, int) and declared > 0 else 0
    artifact = _new_artifact(db, storage, filename, actor, settings, declared_size)
    writer = HashingWriter(storage.path(artifact.storage_key), UNLIMITED)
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
        raise CatalogError("Файл слишком большой") from exc
    except OSError as exc:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise CatalogError("Не удалось сохранить файл: недостаточно места или ошибка диска") from exc
    except Exception:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise
    artifact = _finish_artifact(db, storage, artifact, sha256, size, settings, actor)
    return _publish(db, app, version_text, artifact, settings, store, storage, actor, changelog)


def quick_release_path(
    app: App,
    version_text: str,
    path: Path,
    *,
    db: Session,
    storage: Storage,
    settings: Settings,
    store: SettingsStore,
    actor: User | None = None,
    changelog: str = "",
) -> Version:
    """Выпускает обновление из файла на диске сервера (команда `release` в консоли)."""
    version_text = _check_version(db, app, version_text)
    source = Path(path).expanduser()
    if not source.is_file():
        raise CatalogError(f"Файл не найден: {source}")
    filename = sanitize_filename(source.name, fallback="package")
    artifact = _new_artifact(db, storage, filename, actor, settings, source.stat().st_size)
    writer = HashingWriter(storage.path(artifact.storage_key), UNLIMITED)
    try:
        with source.open("rb") as stream:
            _copy(stream, writer)
        sha256, size = writer.finish()
    except OSError as exc:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise CatalogError(f"Не удалось прочитать файл: {exc}") from exc
    except Exception:
        writer.abort()
        db.delete(artifact)
        db.flush()
        raise
    artifact = _finish_artifact(db, storage, artifact, sha256, size, settings, actor)
    return _publish(db, app, version_text, artifact, settings, store, storage, actor, changelog)


def _copy(stream: BinaryIO, writer: HashingWriter) -> None:
    while True:
        chunk = stream.read(CHUNK)
        if not chunk:
            break
        writer.write(chunk)


__all__ = [
    "latest_version_text",
    "quick_release_path",
    "quick_release_upload",
    "suggest_next_version",
]
