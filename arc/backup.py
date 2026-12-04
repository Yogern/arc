"""Резервные копии каталога: метаданные и конфигурация, без секретов и бинарных пакетов.

Копия — это gzip-JSON с метаданными и отдельный manifest с контрольными суммами.
Если задан ``BACKUP_ENCRYPTION_KEY``, полезная нагрузка шифруется AES-256-GCM
до записи и отправки; ключ в копию не помещается.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, select
from sqlalchemy.orm import Session

from arc import __version__
from arc.config import Settings
from arc.constants import ArtifactState, VersionStatus
from arc.models import (
    App,
    AppAsset,
    AppSlugRedirect,
    Artifact,
    Assignment,
    Backup,
    Group,
    GroupMember,
    Setting,
    User,
    Version,
    utcnow,
)
from arc.settings_store import SettingsStore
from arc.storage import Storage

BACKUP_FORMAT = "arc-backup"
FORMAT_VERSION = 1
MAGIC = b"ARC1"
AAD = b"arc-backup-v1"

EXCLUDED = [
    "Секреты и ключи шифрования",
    "Пароли и их хеши",
    "MFA-секреты и коды восстановления",
    "Токены сессий, устройств и OAuth",
    "Исходный код приложений",
    "Бинарные пакеты, установщики и изображения",
    "Журнал аудита",
]

_APP_FIELDS = (
    "id",
    "slug",
    "name",
    "summary",
    "description",
    "category",
    "publisher",
    "publisher_verified",
    "website_url",
    "license",
    "supported_windows",
    "architectures",
    "status",
    "is_system",
    "distribution_rights",
    "rights_note",
    "rights_confirmed_at",
    "icon_asset_id",
    "created_at",
    "updated_at",
    "published_at",
    "archived_at",
)
_ASSET_FIELDS = ("id", "app_id", "kind", "filename", "mime", "size", "sha256", "storage_key", "created_at")
_ARTIFACT_FIELDS = (
    "id",
    "sha256",
    "size",
    "filename",
    "content_type",
    "detected_type",
    "kind",
    "state",
    "storage_key",
    "signature",
    "av_status",
    "av_scanner",
    "av_checked_at",
    "created_at",
)
_VERSION_FIELDS = (
    "id",
    "app_id",
    "version",
    "status",
    "changelog",
    "release_date",
    "supported_windows",
    "architectures",
    "artifact_id",
    "notes",
    "created_at",
    "updated_at",
    "published_at",
)
_ASSIGNMENT_FIELDS = ("id", "app_id", "version_id", "user_id", "group_id", "note", "created_at", "revoked_at")
_GROUP_FIELDS = ("id", "name", "description", "created_at")
_USER_FIELDS = ("id", "email", "role", "is_active", "display_name", "created_at", "last_login_at")
_DEVICE_FIELDS = (
    "id",
    "user_id",
    "device_uid",
    "name",
    "platform",
    "client_version",
    "registered_at",
    "last_seen_at",
    "revoked_at",
)


class BackupError(ValueError):
    """Копия повреждена, зашифрована неизвестным ключом или не прошла проверку."""


@dataclass
class VerifyResult:
    ok: bool
    message: str
    manifest: dict[str, Any] = field(default_factory=dict)
    payload: dict[str, Any] | None = None


def _serialize(obj: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for name in fields:
        value = getattr(obj, name, None)
        if not isinstance(value, str) and (isinstance(value, datetime) or hasattr(value, "isoformat")):
            value = value.isoformat()
        row[name] = value
    return row


def _rows(db: Session, model: Any, fields: tuple[str, ...], order: Any = None) -> list[dict[str, Any]]:
    stmt = select(model)
    if order is not None:
        stmt = stmt.order_by(order)
    return [_serialize(obj, fields) for obj in db.execute(stmt).scalars()]


def build_payload(db: Session, store: SettingsStore, include_users: bool) -> dict[str, Any]:
    from arc.models import Device

    includes = [
        "apps",
        "versions",
        "artifacts (только метаданные)",
        "assets (только метаданные)",
        "assignments",
        "groups",
        "settings",
        "slug_redirects",
    ]
    payload: dict[str, Any] = {
        "format": BACKUP_FORMAT,
        "format_version": FORMAT_VERSION,
        "created_at": utcnow().isoformat(),
        "app_version": __version__,
        "includes": includes,
        "excluded": EXCLUDED,
        "apps": _rows(db, App, _APP_FIELDS, App.created_at),
        "assets": _rows(db, AppAsset, _ASSET_FIELDS, AppAsset.created_at),
        "artifacts": _rows(db, Artifact, _ARTIFACT_FIELDS, Artifact.created_at),
        "versions": _rows(db, Version, _VERSION_FIELDS, Version.created_at),
        "assignments": _rows(db, Assignment, _ASSIGNMENT_FIELDS, Assignment.created_at),
        "groups": _rows(db, Group, _GROUP_FIELDS, Group.created_at),
        "group_members": [
            {"group_id": m.group_id, "user_id": m.user_id} for m in db.execute(select(GroupMember)).scalars()
        ],
        "settings": [
            {"key": s.key, "value": s.value}
            for s in db.execute(select(Setting).order_by(Setting.key)).scalars()
        ],
        "slug_redirects": _rows(
            db, AppSlugRedirect, ("id", "slug", "app_id", "created_at"), AppSlugRedirect.created_at
        ),
    }
    if include_users:
        payload["includes"].append("users (без паролей и секретов)")
        payload["includes"].append("devices (без токенов)")
        payload["users"] = _rows(db, User, _USER_FIELDS, User.created_at)
        payload["devices"] = _rows(db, Device, _DEVICE_FIELDS, Device.registered_at)
    return payload


def encrypt_payload(data: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, data, AAD)


def decrypt_payload(blob: bytes, key: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 12 + 16:
        raise BackupError("Неверный формат зашифрованной копии")
    try:
        return AESGCM(key).decrypt(blob[len(MAGIC) : len(MAGIC) + 12], blob[len(MAGIC) + 12 :], AAD)
    except InvalidTag as exc:
        raise BackupError("Не удалось расшифровать копию: неверный ключ или файл повреждён") from exc


def _plaintext_bytes(payload: dict[str, Any]) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw, compresslevel=6, mtime=0)


def create_backup(
    db: Session,
    *,
    storage: Storage,
    settings: Settings,
    store: SettingsStore,
    kind: str = "manual",
    created_by: str | None = None,
) -> Backup:
    """Создаёт локальную резервную копию. Вызывается только из worker-а."""
    include_users = bool(store.get(db, "backups.include_users"))
    payload = build_payload(db, store, include_users)
    plaintext = _plaintext_bytes(payload)
    key = settings.backup_key_bytes
    encrypted = key is not None
    blob = encrypt_payload(plaintext, key) if key else plaintext

    stamp = utcnow().strftime("%Y%m%d-%H%M%S")
    filename = f"arc-backup-{stamp}.json.gz" + (".enc" if encrypted else "")
    manifest_name = f"arc-backup-{stamp}.manifest.json"
    manifest = {
        "format": BACKUP_FORMAT,
        "format_version": FORMAT_VERSION,
        "created_at": payload["created_at"],
        "app_version": __version__,
        "includes": payload["includes"],
        "excluded": EXCLUDED,
        "encrypted": encrypted,
        "cipher": "AES-256-GCM" if encrypted else None,
        "file": filename,
        "file_size": len(blob),
        "file_sha256": hashlib.sha256(blob).hexdigest(),
        "plaintext_size": len(plaintext),
        "plaintext_sha256": hashlib.sha256(plaintext).hexdigest(),
        "counts": _counts(payload),
    }

    backup = Backup(
        kind=kind,
        status="ready",
        format_version=FORMAT_VERSION,
        encrypted=encrypted,
        size=len(blob),
        sha256=manifest["file_sha256"],
        plaintext_sha256=manifest["plaintext_sha256"],
        includes=payload["includes"],
        manifest=manifest,
        created_by=created_by,
    )
    db.add(backup)
    db.flush()
    backup.storage_key = Storage.key_for_backup(backup.id, filename)
    storage.write_bytes(backup.storage_key, blob)
    storage.write_bytes(
        Storage.key_for_backup(backup.id, manifest_name),
        json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    backup.manifest = {**manifest, "manifest_file": manifest_name}
    storage.invalidate_usage()
    db.flush()
    return backup


def _counts(payload: dict[str, Any]) -> dict[str, int]:
    return {
        name: len(payload.get(name, []) or [])
        for name in (
            "apps",
            "versions",
            "artifacts",
            "assets",
            "assignments",
            "groups",
            "users",
            "devices",
            "settings",
        )
    }


def manifest_name(backup: Backup) -> str:
    return str((backup.manifest or {}).get("manifest_file") or "")


def verify_backup(
    db: Session,
    backup: Backup,
    *,
    storage: Storage,
    settings: Settings,
) -> VerifyResult:
    """Проверяет целостность копии: хеши, формат, при необходимости расшифровку."""
    if not backup.storage_key or not storage.exists(backup.storage_key):
        return VerifyResult(False, "Файл резервной копии не найден в хранилище")
    blob = storage.path(backup.storage_key).read_bytes()
    actual = hashlib.sha256(blob).hexdigest()
    if backup.sha256 and actual != backup.sha256:
        return VerifyResult(False, "Контрольная сумма файла не совпадает с manifest")

    manifest = backup.manifest or {}
    if manifest.get("file_sha256") and manifest["file_sha256"] != actual:
        return VerifyResult(False, "Контрольная сумма файла не совпадает с manifest")

    encrypted = blob.startswith(MAGIC)
    if encrypted:
        key = settings.backup_key_bytes
        if key is None:
            return VerifyResult(False, "Копия зашифрована, но BACKUP_ENCRYPTION_KEY не задан")
        try:
            plaintext = decrypt_payload(blob, key)
        except BackupError as exc:
            return VerifyResult(False, str(exc))
    else:
        plaintext = blob

    if (
        manifest.get("plaintext_sha256")
        and hashlib.sha256(plaintext).hexdigest() != manifest["plaintext_sha256"]
    ):
        return VerifyResult(False, "Контрольная сумма содержимого не совпадает с manifest")
    try:
        payload = json.loads(gzip.decompress(plaintext).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return VerifyResult(False, f"Не удалось прочитать содержимое копии: {exc}")
    if payload.get("format") != BACKUP_FORMAT:
        return VerifyResult(False, "Неизвестный формат резервной копии")
    if int(payload.get("format_version", 0)) > FORMAT_VERSION:
        return VerifyResult(False, "Копия создана более новой версией ARC")
    return VerifyResult(True, "Формат и контрольные суммы в порядке", manifest, payload)


def preview_restore(db: Session, payload: dict[str, Any], storage: Storage) -> dict[str, Any]:
    """Показывает, что изменится при восстановлении, без изменения данных."""
    apps = payload.get("apps", [])
    versions = payload.get("versions", [])
    assignments = payload.get("assignments", [])
    existing_apps = {app.id: app for app in db.execute(select(App)).scalars()}
    slugs = {app.slug: app.id for app in existing_apps.values()}
    user_ids = {row[0] for row in db.execute(select(User.id))}
    group_ids = {row[0] for row in db.execute(select(Group.id))}

    new_apps, updated_apps, conflicts = [], [], []
    for row in apps:
        current = existing_apps.get(row["id"])
        if current is None:
            if row["slug"] in slugs:
                conflicts.append(row["slug"])
            else:
                new_apps.append(row["slug"])
        elif current.slug != row["slug"] or current.status != row["status"] or current.name != row["name"]:
            updated_apps.append(row["slug"])

    artifacts = {row["id"]: row for row in payload.get("artifacts", [])}
    missing_files: list[str] = []
    for version in versions:
        artifact_id = version.get("artifact_id")
        if not artifact_id:
            continue
        artifact = artifacts.get(artifact_id)
        if artifact is None or not storage.exists(artifact.get("storage_key", "")):
            missing_files.append(f"{version.get('version', '?')} ({version.get('id', '')[:8]})")

    skipped_assignments = 0
    for row in assignments:
        if row.get("revoked_at"):
            continue
        if (row.get("user_id") and row["user_id"] not in user_ids) or (
            row.get("group_id") and row["group_id"] not in group_ids
        ):
            skipped_assignments += 1

    settings_changed = []
    current_settings = {s.key: s.value for s in db.execute(select(Setting)).scalars()}
    for row in payload.get("settings", []):
        if current_settings.get(row["key"]) != row["value"]:
            settings_changed.append(row["key"])

    return {
        "counts": _counts(payload),
        "new_apps": new_apps,
        "updated_apps": updated_apps,
        "conflicts": conflicts,
        "missing_files": missing_files,
        "skipped_assignments": skipped_assignments,
        "settings_changed": settings_changed,
        "users_note": "Учётные записи и устройства не восстанавливаются: пароли и токены в копию не попадают.",
    }


def restore_payload(
    db: Session,
    payload: dict[str, Any],
    *,
    storage: Storage,
    store: SettingsStore,
    actor: User | None = None,
) -> dict[str, Any]:
    """Восстанавливает метаданные каталога. Возвращает отчёт. Коммит делает вызывающий код."""
    report: dict[str, Any] = {"apps": 0, "versions": 0, "assignments": 0, "warnings": []}
    warnings: list[str] = report["warnings"]

    # Настройки (только известные и прошедшие валидацию)
    for row in payload.get("settings", []):
        key = row.get("key")
        if key not in store.definitions:
            continue
        try:
            store.set(db, key, row.get("value", {}).get("v"), actor)
        except ValueError as exc:
            warnings.append(f"Настройка {key} пропущена: {exc}")

    # Приложения
    slugs = {app.slug: app.id for app in db.execute(select(App)).scalars()}
    for row in payload.get("apps", []):
        app = db.get(App, row["id"])
        if app is None:
            if row["slug"] in slugs:
                warnings.append(f"Приложение {row['name']} пропущено: slug {row['slug']} занят")
                continue
            app = App(id=row["id"])
            db.add(app)
        elif app.slug != row["slug"] and row["slug"] in slugs and slugs[row["slug"]] != app.id:
            warnings.append(f"Slug {row['slug']} не восстановлен: занят другим приложением")
            row = {**row, "slug": app.slug}
        _apply(app, row, _APP_FIELDS, frozenset({"id", "created_at"}))
        slugs[app.slug] = app.id
        report["apps"] += 1
    db.flush()

    # Старые slug
    for row in payload.get("slug_redirects", []):
        if row["slug"] in slugs or db.get(App, row["app_id"]) is None:
            continue
        if db.execute(select(AppSlugRedirect.id).where(AppSlugRedirect.slug == row["slug"])).first():
            continue
        db.add(AppSlugRedirect(id=row["id"], slug=row["slug"], app_id=row["app_id"]))

    # Артефакты и изображения — только метаданные; файл должен существовать
    for row in payload.get("artifacts", []):
        artifact = db.get(Artifact, row["id"])
        if artifact is None:
            if not storage.exists(row.get("storage_key", "")):
                continue
            artifact = Artifact(id=row["id"])
            db.add(artifact)
        _apply(artifact, row, _ARTIFACT_FIELDS)
    for row in payload.get("assets", []):
        asset = db.get(AppAsset, row["id"])
        if asset is None:
            if not storage.exists(row.get("storage_key", "")) or db.get(App, row["app_id"]) is None:
                continue
            asset = AppAsset(id=row["id"])
            db.add(asset)
        _apply(asset, row, _ASSET_FIELDS)
    db.flush()

    # Версии
    for row in payload.get("versions", []):
        if db.get(App, row["app_id"]) is None:
            continue
        version = db.get(Version, row["id"])
        if version is None:
            version = Version(id=row["id"])
            db.add(version)
        _apply(version, row, _VERSION_FIELDS)
        artifact_id = row.get("artifact_id")
        if artifact_id:
            artifact = db.get(Artifact, artifact_id)
            if artifact is None or not storage.exists(artifact.storage_key):
                version.artifact_id = None
                version.status = VersionStatus.DRAFT.value
                warnings.append(
                    f"Версия {row.get('version')} переведена в черновик: файл пакета отсутствует в хранилище"
                )
            elif artifact.state == ArtifactState.DELETED.value:
                artifact.state = ArtifactState.QUARANTINE.value
        report["versions"] += 1
    db.flush()

    # Группы
    for row in payload.get("groups", []):
        group = db.get(Group, row["id"])
        if group is None:
            if db.execute(select(Group.id).where(Group.name == row["name"])).first():
                continue
            group = Group(id=row["id"])
            db.add(group)
        _apply(group, row, _GROUP_FIELDS)
    db.flush()

    # Назначения — только для существующих пользователей и групп
    user_ids = {row[0] for row in db.execute(select(User.id))}
    group_ids = {row[0] for row in db.execute(select(Group.id))}
    for row in payload.get("assignments", []):
        if db.get(App, row["app_id"]) is None:
            continue
        if row.get("user_id") and row["user_id"] not in user_ids:
            continue
        if row.get("group_id") and row["group_id"] not in group_ids:
            continue
        assignment = db.get(Assignment, row["id"])
        if assignment is None:
            assignment = Assignment(id=row["id"])
            db.add(assignment)
        _apply(assignment, row, _ASSIGNMENT_FIELDS)
        report["assignments"] += 1
    db.flush()
    store.invalidate()
    return report


def _is_datetime_column(column_type: Any) -> bool:
    """Колонка даты/времени, в том числе обёрнутая в ``TypeDecorator`` (``UTCDateTime``)."""
    if isinstance(column_type, DateTime):
        return True
    impl = getattr(column_type, "impl", None)
    return isinstance(impl, DateTime) or isinstance(getattr(impl, "impl", None), DateTime)


def _coerce(current: Any, value: Any, column_type: Any = None) -> Any:
    """Приводит значение из JSON к типу колонки.

    У только что созданного объекта атрибуты ещё ``None`` (значения по умолчанию
    применяются при INSERT), поэтому тип берётся из описания колонки, а не из
    текущего значения: иначе дата из копии попадёт в базу строкой.
    """
    if value is None:
        return None
    is_datetime = isinstance(current, datetime) or _is_datetime_column(column_type)
    if is_datetime and isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return current
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return value


def _apply(
    obj: Any, row: dict[str, Any], fields: tuple[str, ...], skip: frozenset[str] = frozenset({"id"})
) -> None:
    """Записывает поля из копии в объект модели с учётом типов колонок."""
    model = type(obj)
    for name in fields:
        if name in skip:
            continue
        column = getattr(model, name, None)
        setattr(obj, name, _coerce(getattr(obj, name), row.get(name), getattr(column, "type", None)))


def delete_backup(db: Session, backup: Backup, storage: Storage) -> None:
    if backup.storage_key:
        storage.remove(backup.storage_key)
    name = manifest_name(backup)
    if name:
        storage.remove(Storage.key_for_backup(backup.id, name))
    backup.deleted_at = utcnow()
    storage.invalidate_usage()
    db.flush()


def list_backups(db: Session) -> list[Backup]:
    return list(
        db.execute(
            select(Backup).where(Backup.deleted_at.is_(None)).order_by(Backup.created_at.desc())
        ).scalars()
    )
