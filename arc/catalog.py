"""Бизнес-логика каталога: slug, публичный список, публикация версий и приложений."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote

from sqlalchemy import Select, Text, cast, desc, func, or_, select
from sqlalchemy.orm import Session, selectinload

from arc.config import Settings
from arc.constants import (
    RESERVED_SLUGS,
    AppStatus,
    ArtifactState,
    AvStatus,
    DistributionRights,
    VersionStatus,
)
from arc.models import (
    App,
    AppAsset,
    AppSlugRedirect,
    Artifact,
    Assignment,
    DownloadEvent,
    InstallEvent,
    User,
    Version,
    utcnow,
)
from arc.settings_store import SettingsStore
from arc.storage import Storage

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
MAX_SLUG_LENGTH = 64

_TRANSLIT = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
}


class CatalogError(ValueError):
    """Операция отклонена по правилам каталога."""


# --- Slug ---


def slugify(text: str) -> str:
    lowered = (text or "").lower()
    out = "".join(_TRANSLIT.get(ch, ch) for ch in lowered)
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")
    out = re.sub(r"-{2,}", "-", out)
    return out[:MAX_SLUG_LENGTH].strip("-")


def validate_slug(raw: str) -> str:
    slug = (raw or "").strip().lower()
    if not slug:
        raise CatalogError("Укажите slug")
    if len(slug) > MAX_SLUG_LENGTH:
        raise CatalogError(f"Slug не длиннее {MAX_SLUG_LENGTH} символов")
    if not SLUG_RE.match(slug):
        raise CatalogError("Slug может содержать только строчные латинские буквы, цифры и дефис")
    if slug in RESERVED_SLUGS:
        raise CatalogError("Этот slug зарезервирован системой")
    return slug


def slug_available(db: Session, slug: str, exclude_app_id: str | None = None) -> bool:
    stmt = select(App.id).where(App.slug == slug)
    if exclude_app_id:
        stmt = stmt.where(App.id != exclude_app_id)
    if db.execute(stmt.limit(1)).first():
        return False
    redirect = db.execute(select(AppSlugRedirect.id).where(AppSlugRedirect.slug == slug).limit(1)).first()
    return redirect is None


def change_slug(db: Session, app: App, new_slug: str) -> None:
    """Меняет slug и сохраняет старый как безопасный редирект."""
    if new_slug == app.slug:
        return
    if not slug_available(db, new_slug, exclude_app_id=app.id):
        raise CatalogError("Такой slug уже занят другим приложением или сохранён как старый адрес")
    old_slug = app.slug
    existing = db.execute(
        select(AppSlugRedirect).where(AppSlugRedirect.slug == old_slug)
    ).scalar_one_or_none()
    if existing is None:
        db.add(AppSlugRedirect(slug=old_slug, app_id=app.id))
    else:
        existing.app_id = app.id
    app.slug = new_slug
    db.flush()


# --- Запросы ---


def published_version_subquery():  # type: ignore[no-untyped-def]
    return (
        select(Version.app_id, func.max(Version.published_at).label("last_published"))
        .where(Version.status == VersionStatus.PUBLISHED.value)
        .group_by(Version.app_id)
        .subquery()
    )


@dataclass
class AppListItem:
    app: App
    version: Version | None


def list_public_apps(
    db: Session,
    *,
    q: str = "",
    category: str = "",
    arch: str = "",
    windows: str = "",
    sort: str = "new",
    page: int = 1,
    page_size: int = 12,
) -> tuple[list[AppListItem], int]:
    """Возвращает страницу опубликованных приложений и общее количество."""
    stmt: Select = select(App).where(App.status == AppStatus.PUBLISHED.value)
    q = (q or "").strip()
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(App.name.ilike(pattern), App.summary.ilike(pattern), App.publisher.ilike(pattern))
        )
    if category:
        stmt = stmt.where(App.category == category)
    if arch:
        stmt = stmt.where(cast(App.architectures, Text).like(f'%"{arch}"%'))
    if windows:
        stmt = stmt.where(cast(App.supported_windows, Text).like(f'%"{windows}"%'))

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = int(db.execute(count_stmt).scalar_one())

    if sort == "name":
        stmt = stmt.order_by(func.lower(App.name).asc())
    elif sort == "updated":
        stmt = stmt.order_by(desc(App.updated_at))
    else:
        stmt = stmt.order_by(desc(App.published_at), desc(App.created_at))

    page = max(1, page)
    apps = list(db.execute(stmt.offset((page - 1) * page_size).limit(page_size)).scalars())
    versions = latest_published_versions(db, [app.id for app in apps])
    items = [AppListItem(app=app, version=versions.get(app.id)) for app in apps]
    return items, total


def latest_published_versions(db: Session, app_ids: list[str]) -> dict[str, Version]:
    """Последняя опубликованная версия каждого приложения: один запрос, по одной строке на приложение.

    Ранжирование выполняется в БД (оконная функция), поэтому не загружаются все
    опубликованные версии; файлы версий подгружаются одним дополнительным запросом.
    """
    if not app_ids:
        return {}
    ranked = (
        select(
            Version.id.label("id"),
            func.row_number()
            .over(
                partition_by=Version.app_id,
                order_by=(desc(Version.published_at), desc(Version.created_at)),
            )
            .label("rank"),
        )
        .where(Version.app_id.in_(app_ids), Version.status == VersionStatus.PUBLISHED.value)
        .subquery()
    )
    stmt = (
        select(Version)
        .join(ranked, Version.id == ranked.c.id)
        .where(ranked.c.rank == 1)
        .options(selectinload(Version.artifact))
    )
    return {version.app_id: version for version in db.execute(stmt).scalars()}


def get_public_app(db: Session, slug: str) -> App | None:
    return db.execute(
        select(App).where(App.slug == slug, App.status == AppStatus.PUBLISHED.value)
    ).scalar_one_or_none()


def get_redirect(db: Session, slug: str) -> AppSlugRedirect | None:
    return db.execute(select(AppSlugRedirect).where(AppSlugRedirect.slug == slug)).scalar_one_or_none()


def published_versions(db: Session, app_id: str) -> list[Version]:
    return list(
        db.execute(
            select(Version)
            .where(Version.app_id == app_id, Version.status == VersionStatus.PUBLISHED.value)
            .order_by(desc(Version.published_at), desc(Version.created_at))
            .options(selectinload(Version.artifact))
        ).scalars()
    )


def all_versions(db: Session, app_id: str) -> list[Version]:
    return list(
        db.execute(
            select(Version)
            .where(Version.app_id == app_id)
            .order_by(desc(Version.created_at), desc(Version.published_at))
        ).scalars()
    )


def screenshots(db: Session, app_id: str) -> list[AppAsset]:
    return list(
        db.execute(
            select(AppAsset)
            .where(AppAsset.app_id == app_id, AppAsset.kind == "screenshot")
            .order_by(AppAsset.created_at)
        ).scalars()
    )


def download_url(artifact: Artifact, settings: Settings) -> str:
    """Постоянный (неизменяемый) адрес опубликованного файла."""
    name = quote(artifact.filename, safe="")
    base = settings.public_download_base_url.rstrip("/")
    if base:
        return f"{base}/d/{artifact.sha256}/{name}"
    return f"/d/{artifact.sha256}/{name}"


def media_url(asset: AppAsset, settings: Settings) -> str:
    name = quote(asset.filename, safe="")
    base = settings.public_download_base_url.rstrip("/")
    if base:
        return f"{base}/media/{asset.sha256}/{name}"
    return f"/media/{asset.sha256}/{name}"


def find_downloadable_artifact(db: Session, sha256: str) -> Artifact | None:
    """Находит опубликованный артефакт, доступный для скачивания."""
    if not re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        return None
    stmt = (
        select(Artifact)
        .join(Version, Version.artifact_id == Artifact.id)
        .join(App, App.id == Version.app_id)
        .where(
            Artifact.sha256 == sha256,
            Artifact.state == ArtifactState.PUBLIC.value,
            Version.status == VersionStatus.PUBLISHED.value,
            App.status == AppStatus.PUBLISHED.value,
        )
        .limit(1)
    )
    return db.execute(stmt).scalar_one_or_none()


def find_public_asset(db: Session, sha256: str) -> AppAsset | None:
    if not re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        return None
    return db.execute(select(AppAsset).where(AppAsset.sha256 == sha256).limit(1)).scalar_one_or_none()


# --- Публикация ---


def publish_version(
    db: Session,
    *,
    version: Version,
    actor: User | None,
    settings: Settings,
    store: SettingsStore,
    storage: Storage,
    acknowledge_no_av: bool = False,
    force: bool = False,
) -> None:
    """Публикует версию: проверяет артефакт и переносит его в публичное хранилище.

    ``force=True`` — быстрый выпуск владельцем: подтверждение прав и антивирус
    не требуются (проверки остаются справочной информацией).
    """
    app = db.get(App, version.app_id)
    if app is None:
        raise CatalogError("Приложение не найдено")
    if not force:
        if app.distribution_rights != DistributionRights.OWN.value:
            raise CatalogError(
                "Для этого приложения публикация файлов запрещена: подтвердите право распространения "
                "или оставьте только ссылку на официальный источник."
            )
        if app.rights_confirmed_at is None:
            raise CatalogError("Сначала подтвердите право распространения в карточке приложения")
    artifact = version.artifact
    if artifact is None:
        raise CatalogError("У версии нет загруженного файла")
    if artifact.kind != "package" and artifact.kind != "client":
        raise CatalogError("Опубликовать можно только готовый пакет")
    if artifact.state == ArtifactState.DELETED.value:
        raise CatalogError("Файл удалён")
    if not re.fullmatch(r"[0-9a-f]{64}", artifact.sha256 or ""):
        raise CatalogError("У файла не рассчитана контрольная сумма")
    if artifact.av_status == AvStatus.INFECTED.value and not force:
        raise CatalogError("Антивирус обнаружил угрозу — публикация запрещена")
    require_av = bool(store.get(db, "publishing.require_clean_av")) and not force
    if require_av and artifact.av_status != AvStatus.CLEAN.value and not acknowledge_no_av:
        raise CatalogError(
            "Антивирусная проверка не выполнена. Дождитесь результата сканирования или "
            "отключите требование в настройках (только владелец)."
        )

    if artifact.state != ArtifactState.PUBLIC.value:
        ext = _artifact_extension(artifact.filename)
        public_key = Storage.key_for_public(artifact.sha256, ext)
        if storage.exists(public_key):
            storage.remove(artifact.storage_key)  # дедупликация по SHA-256
        else:
            storage.move(artifact.storage_key, public_key)
        artifact.storage_key = public_key
        artifact.state = ArtifactState.PUBLIC.value

    version.status = VersionStatus.PUBLISHED.value
    version.published_at = utcnow()
    app.updated_at = utcnow()
    db.flush()


def unpublish_version(db: Session, version: Version) -> None:
    version.status = VersionStatus.UNPUBLISHED.value
    app = db.get(App, version.app_id)
    if app is not None:
        app.updated_at = utcnow()
    db.flush()


def publish_app(db: Session, app: App) -> None:
    if app.distribution_rights == DistributionRights.OWN.value:
        has_published = db.execute(
            select(Version.id)
            .where(Version.app_id == app.id, Version.status == VersionStatus.PUBLISHED.value)
            .limit(1)
        ).first()
        if not has_published:
            raise CatalogError(
                "Нельзя опубликовать приложение без опубликованной версии. "
                "Сначала опубликуйте версию или укажите режим «только официальный источник»."
            )
    app.status = AppStatus.PUBLISHED.value
    if app.published_at is None:
        app.published_at = utcnow()
    app.archived_at = None
    app.updated_at = utcnow()
    db.flush()


def unpublish_app(db: Session, app: App) -> None:
    app.status = AppStatus.UNPUBLISHED.value
    app.updated_at = utcnow()
    db.flush()


def archive_app(db: Session, app: App) -> None:
    app.status = AppStatus.ARCHIVED.value
    app.archived_at = utcnow()
    app.updated_at = utcnow()
    db.flush()


def restore_app(db: Session, app: App) -> None:
    app.status = AppStatus.DRAFT.value
    app.archived_at = None
    app.updated_at = utcnow()
    db.flush()


def app_delete_blockers(db: Session, app: App) -> list[str]:
    """Причины, по которым приложение нельзя удалить (есть ссылки на версии)."""
    blockers: list[str] = []
    version_ids = [row[0] for row in db.execute(select(Version.id).where(Version.app_id == app.id))]
    if version_ids:
        downloads = db.execute(
            select(func.count()).select_from(DownloadEvent).where(DownloadEvent.version_id.in_(version_ids))
        ).scalar_one()
        if downloads:
            blockers.append(f"Зафиксировано загрузок: {downloads}")
        installs = db.execute(
            select(func.count()).select_from(InstallEvent).where(InstallEvent.version_id.in_(version_ids))
        ).scalar_one()
        if installs:
            blockers.append(f"Зафиксировано статусов установки: {installs}")
    assignments = db.execute(
        select(func.count()).select_from(Assignment).where(Assignment.app_id == app.id)
    ).scalar_one()
    if assignments:
        blockers.append(f"Назначений пользователям: {assignments}")
    return blockers


def delete_app(db: Session, app: App, storage: Storage) -> None:
    """Удаляет приложение и его версии; артефакты без ссылок удаляются вместе с файлами."""
    blockers = app_delete_blockers(db, app)
    if blockers:
        raise CatalogError(
            "Удаление невозможно: " + "; ".join(blockers) + ". Используйте архивацию или снимите назначения."
        )
    artifacts = list(
        db.execute(
            select(Artifact).join(Version, Version.artifact_id == Artifact.id).where(Version.app_id == app.id)
        )
        .scalars()
        .unique()
    )
    db.delete(app)
    db.flush()
    for artifact in artifacts:
        still_used = db.execute(select(Version.id).where(Version.artifact_id == artifact.id).limit(1)).first()
        if still_used:
            continue
        _delete_artifact(db, artifact, storage, reason="Приложение удалено")


def _delete_artifact(db: Session, artifact: Artifact, storage: Storage, reason: str) -> None:
    key = artifact.storage_key
    others = db.execute(
        select(Artifact.id).where(
            Artifact.storage_key == key,
            Artifact.id != artifact.id,
            Artifact.state != ArtifactState.DELETED.value,
        )
    ).first()
    if not others:
        storage.remove(key)
    artifact.state = ArtifactState.DELETED.value
    artifact.deleted_reason = reason
    artifact.updated_at = utcnow()
    db.flush()


def delete_version(db: Session, version: Version, storage: Storage) -> None:
    """Удаляет версию, если на неё нет ссылок. Иначе — только снимает с публикации."""
    downloads = db.execute(
        select(func.count()).select_from(DownloadEvent).where(DownloadEvent.version_id == version.id)
    ).scalar_one()
    installs = db.execute(
        select(func.count()).select_from(InstallEvent).where(InstallEvent.version_id == version.id)
    ).scalar_one()
    if downloads or installs:
        raise CatalogError(
            "Версию нельзя удалить: есть записи о загрузках или установках. Снимите её с публикации."
        )
    if version.status == VersionStatus.PUBLISHED.value:
        raise CatalogError("Сначала снимите версию с публикации")
    artifact = version.artifact
    db.delete(version)
    db.flush()
    if artifact is not None:
        still_used = db.execute(select(Version.id).where(Version.artifact_id == artifact.id).limit(1)).first()
        if not still_used:
            _delete_artifact(db, artifact, storage, reason="Версия удалена")


def _artifact_extension(filename: str) -> str:
    lowered = (filename or "").lower()
    if lowered.endswith(".msixbundle"):
        return ".msixbundle"
    idx = lowered.rfind(".")
    return lowered[idx:] if idx >= 0 else ""


def compare_versions(current: Version, previous: Version | None) -> dict[str, object]:
    """Сравнение версии с предыдущей для экрана администратора."""
    if previous is None:
        return {"has_previous": False}
    cur_art = current.artifact
    prev_art = previous.artifact
    return {
        "has_previous": True,
        "previous": previous,
        "size_delta": (cur_art.size - prev_art.size) if cur_art and prev_art else None,
        "sha_changed": (cur_art.sha256 != prev_art.sha256) if cur_art and prev_art else None,
        "signature_changed": (
            (cur_art.signature or {}).get("signer") != (prev_art.signature or {}).get("signer")
            if cur_art and prev_art
            else None
        ),
        "changelog_changed": current.changelog != previous.changelog,
        "windows_changed": sorted(current.supported_windows or [])
        != sorted(previous.supported_windows or []),
        "arch_changed": sorted(current.architectures or []) != sorted(previous.architectures or []),
    }


def previous_version(db: Session, version: Version) -> Version | None:
    """Предыдущая версия того же приложения (по дате создания)."""
    return db.execute(
        select(Version)
        .where(
            Version.app_id == version.app_id,
            Version.id != version.id,
            Version.created_at < version.created_at,
        )
        .order_by(desc(Version.created_at))
        .limit(1)
    ).scalar_one_or_none()


def app_with_slug(db: Session, slug: str) -> App | None:
    return db.execute(select(App).where(App.slug == slug)).scalar_one_or_none()


def version_app(db: Session, version: Version) -> App | None:
    return db.get(App, version.app_id)
