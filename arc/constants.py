"""Константы предметной области: роли, статусы, допустимые значения."""

from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    OWNER = "owner"  # владелец: все права, включая настройки и роли
    EDITOR = "editor"  # редактор каталога: приложения, версии, назначения
    VIEWER = "viewer"  # только просмотр административных данных
    USER = "user"  # обычный пользователь с аккаунтом


ADMIN_ROLES = frozenset({Role.OWNER, Role.EDITOR, Role.VIEWER})
STAFF_WRITE_ROLES = frozenset({Role.OWNER, Role.EDITOR})


class AppStatus(StrEnum):
    DRAFT = "draft"  # черновик
    REVIEWING = "reviewing"  # проверяется
    PENDING = "pending"  # ожидает подтверждения
    PUBLISHED = "published"  # опубликовано
    UNPUBLISHED = "unpublished"  # снято с публикации
    ARCHIVED = "archived"  # архив


class VersionStatus(StrEnum):
    DRAFT = "draft"
    PENDING_REVIEW = "pending_review"
    PUBLISHED = "published"
    UNPUBLISHED = "unpublished"


class ArtifactState(StrEnum):
    QUARANTINE = "quarantine"  # загружен, но не проверен и не опубликован
    PUBLIC = "public"  # опубликован и доступен по неизменяемому URL
    PRIVATE = "private"  # приватный (исходники, служебные файлы)
    DELETED = "deleted"  # файл удалён, метаданные сохранены


class ArtifactKind(StrEnum):
    PACKAGE = "package"  # готовый Windows-пакет
    SOURCE = "source"  # архив исходных файлов для CI
    CLIENT = "client"  # установщик самого клиента ARC


class AvStatus(StrEnum):
    NOT_CONFIGURED = "not_configured"
    PENDING = "pending"
    CLEAN = "clean"
    INFECTED = "infected"
    ERROR = "error"


class BuildStatus(StrEnum):
    QUEUED = "queued"
    BUILDING = "building"
    SUCCESS = "success"
    FAILED = "failed"
    PENDING_REVIEW = "pending_review"
    PUBLISHED = "published"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class BackupStatus(StrEnum):
    CREATING = "creating"
    READY = "ready"
    UPLOADING = "uploading"
    UPLOADED = "uploaded"
    FAILED = "failed"


class RegistrationMode(StrEnum):
    CLOSED = "closed"
    INVITE = "invite"
    OPEN = "open"


class AssetKind(StrEnum):
    ICON = "icon"
    SCREENSHOT = "screenshot"


class DistributionRights(StrEnum):
    OWN = "own"  # администратор подтвердил право распространения
    OFFICIAL_ONLY = "official_only"  # только ссылка на официальный источник


class InstallStatus(StrEnum):
    DOWNLOADED = "downloaded"
    VERIFIED = "verified"
    INSTALL_STARTED = "install_started"
    INSTALLER_FINISHED = "installer_finished"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobKind(StrEnum):
    SCAN_ARTIFACT = "scan_artifact"
    CREATE_BACKUP = "create_backup"
    UPLOAD_BACKUP = "upload_backup"
    RESTORE_BACKUP = "restore_backup"
    TRIGGER_BUILD = "trigger_build"
    CLEANUP_SOURCE = "cleanup_source"
    PRUNE_BACKUPS = "prune_backups"
    PRUNE_IP = "prune_ip"


ROLE_LABELS = {
    Role.OWNER: "Владелец",
    Role.EDITOR: "Редактор каталога",
    Role.VIEWER: "Наблюдатель",
    Role.USER: "Пользователь",
}

APP_STATUS_LABELS = {
    AppStatus.DRAFT: "Черновик",
    AppStatus.REVIEWING: "Проверяется",
    AppStatus.PENDING: "Ожидает подтверждения",
    AppStatus.PUBLISHED: "Опубликовано",
    AppStatus.UNPUBLISHED: "Снято с публикации",
    AppStatus.ARCHIVED: "В архиве",
}

VERSION_STATUS_LABELS = {
    VersionStatus.DRAFT: "Черновик",
    VersionStatus.PENDING_REVIEW: "Ожидает проверки",
    VersionStatus.PUBLISHED: "Опубликовано",
    VersionStatus.UNPUBLISHED: "Снято с публикации",
}

BUILD_STATUS_LABELS = {
    BuildStatus.QUEUED: "В очереди",
    BuildStatus.BUILDING: "Собирается",
    BuildStatus.SUCCESS: "Успешно",
    BuildStatus.FAILED: "Ошибка",
    BuildStatus.PENDING_REVIEW: "Ожидает проверки",
    BuildStatus.PUBLISHED: "Опубликовано",
}

AV_STATUS_LABELS = {
    AvStatus.NOT_CONFIGURED: "Антивирус не настроен",
    AvStatus.PENDING: "Ожидает сканирования",
    AvStatus.CLEAN: "Угроз не найдено",
    AvStatus.INFECTED: "Обнаружена угроза",
    AvStatus.ERROR: "Ошибка сканирования",
}

ARTIFACT_STATE_LABELS = {
    ArtifactState.QUARANTINE: "Карантин",
    ArtifactState.PUBLIC: "Опубликован",
    ArtifactState.PRIVATE: "Приватный",
    ArtifactState.DELETED: "Удалён",
}

INSTALL_STATUS_LABELS = {
    InstallStatus.DOWNLOADED: "Скачано",
    InstallStatus.VERIFIED: "Проверено",
    InstallStatus.INSTALL_STARTED: "Установщик запущен",
    InstallStatus.INSTALLER_FINISHED: "Установщик завершён",
    InstallStatus.FAILED: "Ошибка",
    InstallStatus.CANCELLED: "Отменено пользователем",
}

JOB_KIND_LABELS = {
    JobKind.SCAN_ARTIFACT: "Сканирование файла",
    JobKind.CREATE_BACKUP: "Создание резервной копии",
    JobKind.UPLOAD_BACKUP: "Отправка копии в Google Drive",
    JobKind.RESTORE_BACKUP: "Восстановление из копии",
    JobKind.TRIGGER_BUILD: "Запуск сборки в CI",
    JobKind.CLEANUP_SOURCE: "Удаление исходников",
    JobKind.PRUNE_BACKUPS: "Очистка старых копий",
    JobKind.PRUNE_IP: "Очистка IP-адресов",
}

BACKUP_STATUS_LABELS = {
    BackupStatus.CREATING: "Создаётся",
    BackupStatus.READY: "Готова (локально)",
    BackupStatus.UPLOADING: "Отправляется в Google Drive",
    BackupStatus.UPLOADED: "Отправлена в Google Drive",
    BackupStatus.FAILED: "Ошибка",
}

WINDOWS_VERSIONS = ("Windows 11", "Windows 10", "Windows 8.1", "Windows 7")
ARCHITECTURES = ("x64", "x86", "arm64", "neutral")
DEFAULT_CATEGORIES = (
    "Утилиты",
    "Безопасность",
    "Офис",
    "Разработка",
    "Системные",
    "Сеть",
    "Мультимедиа",
    "Образование",
    "Другое",
)

PRIVACY_NOTICE_VERSION = "1.0"
CONSENT_VERSION = "1.0"

# Данные, которые клиент может передавать после явной регистрации устройства.
DEVICE_COLLECTED_FIELDS = (
    "Случайный идентификатор устройства (генерируется на устройстве, не содержит серийных номеров)",
    "Имя устройства — только если пользователь разрешил его передачу",
    "Версия клиента ARC",
    "Время последней активности (heartbeat)",
    "Статусы загрузки и установки — только после явного действия пользователя",
)

# Зарезервированные slug, которые нельзя использовать приложениям.
RESERVED_SLUGS = frozenset(
    {
        "admin",
        "api",
        "account",
        "apps",
        "app",
        "static",
        "media",
        "d",
        "i",
        "healthz",
        "readyz",
        "login",
        "logout",
        "register",
        "invite",
        "mfa",
        "docs",
        "redoc",
        "openapi",
        "favicon.ico",
        "robots.txt",
        "sitemap.xml",
        "new",
        "edit",
        "settings",
        "users",
        "devices",
        "backups",
        "audit",
        "builds",
        "versions",
        "assignments",
        "jobs",
        "integrations",
    }
)
