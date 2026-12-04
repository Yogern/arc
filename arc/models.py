"""Модели базы данных ARC (SQLAlchemy 2).

Схема минимальна, но покрывает: пользователей и роли, приложения, версии,
артефакты, задания сборки, устройства и регистрацию, назначения, аудит,
резервные копии, задачи и настройки интеграций.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Connection,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from arc.audit_ddl import create_statements, drop_statements
from arc.constants import (
    AppStatus,
    ArtifactKind,
    ArtifactState,
    AssetKind,
    AvStatus,
    BackupStatus,
    BuildStatus,
    DistributionRights,
    InstallStatus,
    JobStatus,
    Role,
    VersionStatus,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return uuid.uuid4().hex


class UTCDateTime(TypeDecorator):
    """Хранит время в UTC; в SQLite — naive UTC, в PostgreSQL — timestamptz."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:  # type: ignore[no-untyped-def]
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        value = value.astimezone(UTC)
        if dialect.name == "sqlite":
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:  # type: ignore[no-untyped-def]
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def _enum_values(enum_cls: type[StrEnum]) -> str:
    return ", ".join(f"'{item.value}'" for item in enum_cls)


def enum_check(column: str, enum_cls: type[StrEnum], name: str) -> CheckConstraint:
    return CheckConstraint(f"{column} in ({_enum_values(enum_cls)})", name=name)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        enum_check("role", Role, "ck_users_role"),
        Index("ix_users_role_active", "role", "is_active"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16), default=Role.USER.value)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    display_name: Mapped[str] = mapped_column(String(120), default="")

    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    mfa_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    mfa_pending_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    mfa_recovery_hashes: Mapped[list[str]] = mapped_column(JSON, default=list)

    preferences: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    deletion_requested_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    @property
    def role_enum(self) -> Role:
        return Role(self.role)


class AuthSession(Base):
    """Серверная сессия. В cookie хранится только случайный токен, здесь — его SHA-256."""

    __tablename__ = "sessions"
    __table_args__ = (Index("ix_sessions_user", "user_id"), Index("ix_sessions_expires", "expires_at"))

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 токена
    user_id: Mapped[str] = mapped_column(String(32), ForeignKey("users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    mfa_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    reauth_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(200), nullable=True)
    flash: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class RateLimitBucket(Base):
    __tablename__ = "rate_limit_buckets"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)
    window_start: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    blocked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class App(Base):
    __tablename__ = "apps"
    __table_args__ = (
        enum_check("status", AppStatus, "ck_apps_status"),
        enum_check("distribution_rights", DistributionRights, "ck_apps_rights"),
        Index("ix_apps_status_category", "status", "category"),
        Index("ix_apps_published_at", "published_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    summary: Mapped[str] = mapped_column(String(300), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(80), default="Другое", index=True)
    publisher: Mapped[str] = mapped_column(String(160), default="")
    publisher_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    website_url: Mapped[str] = mapped_column(String(500), default="")
    license: Mapped[str] = mapped_column(String(200), default="")
    supported_windows: Mapped[list[str]] = mapped_column(JSON, default=list)
    architectures: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default=AppStatus.DRAFT.value)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)

    distribution_rights: Mapped[str] = mapped_column(String(20), default=DistributionRights.OWN.value)
    rights_note: Mapped[str] = mapped_column(String(500), default="")
    rights_confirmed_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    rights_confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    # Внешний ключ добавляется отдельным ALTER TABLE: apps и app_assets ссылаются друг на друга.
    icon_asset_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("app_assets.id", name="fk_apps_icon_asset", ondelete="SET NULL", use_alter=True),
        nullable=True,
    )
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    icon_asset: Mapped[AppAsset | None] = relationship(
        "AppAsset", foreign_keys=[icon_asset_id], lazy="joined"
    )

    @property
    def status_enum(self) -> AppStatus:
        return AppStatus(self.status)


class AppSlugRedirect(Base):
    __tablename__ = "app_slug_redirects"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    app_id: Mapped[str] = mapped_column(String(32), ForeignKey("apps.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AppAsset(Base):
    """Иконки и скриншоты приложений (публичные изображения)."""

    __tablename__ = "app_assets"
    __table_args__ = (
        enum_check("kind", AssetKind, "ck_assets_kind"),
        Index("ix_app_assets_app", "app_id", "kind"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    app_id: Mapped[str] = mapped_column(String(32), ForeignKey("apps.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16), default="screenshot")
    filename: Mapped[str] = mapped_column(String(160))
    mime: Mapped[str] = mapped_column(String(60))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    storage_key: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class Artifact(Base):
    """Загруженный файл: пакет, исходники или установщик клиента."""

    __tablename__ = "artifacts"
    __table_args__ = (
        enum_check("state", ArtifactState, "ck_artifacts_state"),
        enum_check("kind", ArtifactKind, "ck_artifacts_kind"),
        enum_check("av_status", AvStatus, "ck_artifacts_av"),
        Index("ix_artifacts_state_kind", "state", "kind"),
        Index("ix_artifacts_sha_state", "sha256", "state"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(160))
    content_type: Mapped[str] = mapped_column(String(100), default="application/octet-stream")
    detected_type: Mapped[str] = mapped_column(String(40), default="")
    kind: Mapped[str] = mapped_column(String(16), default=ArtifactKind.PACKAGE.value)
    state: Mapped[str] = mapped_column(String(16), default=ArtifactState.QUARANTINE.value)
    storage_key: Mapped[str] = mapped_column(String(200))

    signature: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    package_info: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    av_status: Mapped[str] = mapped_column(String(20), default=AvStatus.PENDING.value)
    av_scanner: Mapped[str | None] = mapped_column(String(60), nullable=True)
    av_detail: Mapped[str] = mapped_column(String(300), default="")
    av_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    source: Mapped[str] = mapped_column(String(20), default="upload")  # upload | ci
    uploaded_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    deleted_reason: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    @property
    def state_enum(self) -> ArtifactState:
        return ArtifactState(self.state)

    @property
    def kind_enum(self) -> ArtifactKind:
        return ArtifactKind(self.kind)

    @property
    def av_status_enum(self) -> AvStatus:
        return AvStatus(self.av_status)


class Version(Base):
    __tablename__ = "versions"
    __table_args__ = (
        enum_check("status", VersionStatus, "ck_versions_status"),
        UniqueConstraint("app_id", "version", name="uq_versions_app_version"),
        Index("ix_versions_app_status", "app_id", "status"),
        Index("ix_versions_published_at", "published_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    app_id: Mapped[str] = mapped_column(String(32), ForeignKey("apps.id", ondelete="CASCADE"))
    version: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default=VersionStatus.DRAFT.value)
    changelog: Mapped[str] = mapped_column(Text, default="")
    release_date: Mapped[Any | None] = mapped_column(Date, nullable=True)
    supported_windows: Mapped[list[str]] = mapped_column(JSON, default=list)
    architectures: Mapped[list[str]] = mapped_column(JSON, default=list)
    artifact_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    artifact: Mapped[Artifact | None] = relationship("Artifact", lazy="joined")

    @property
    def status_enum(self) -> VersionStatus:
        return VersionStatus(self.status)


class BuildJob(Base):
    """Задание на сборку пакета во внешнем изолированном CI."""

    __tablename__ = "build_jobs"
    __table_args__ = (
        enum_check("status", BuildStatus, "ck_builds_status"),
        Index("ix_builds_app_status", "app_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    app_id: Mapped[str] = mapped_column(String(32), ForeignKey("apps.id", ondelete="CASCADE"))
    version: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default=BuildStatus.QUEUED.value)
    source_artifact_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True
    )
    result_artifact_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True
    )
    result_filename: Mapped[str] = mapped_column(String(160), default="")
    ci_provider: Mapped[str] = mapped_column(String(60), default="")
    ci_run_url: Mapped[str] = mapped_column(String(500), default="")
    ci_message: Mapped[str] = mapped_column(String(500), default="")
    log_excerpt: Mapped[str] = mapped_column(Text, default="")
    auto_publish: Mapped[bool] = mapped_column(Boolean, default=False)
    callback_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_token_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    requested_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    source_artifact: Mapped[Artifact | None] = relationship(
        "Artifact", foreign_keys=[source_artifact_id], lazy="joined"
    )
    result_artifact: Mapped[Artifact | None] = relationship(
        "Artifact", foreign_keys=[result_artifact_id], lazy="joined"
    )

    @property
    def status_enum(self) -> BuildStatus:
        return BuildStatus(self.status)


class Group(Base):
    __tablename__ = "groups"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class GroupMember(Base):
    __tablename__ = "group_members"
    __table_args__ = (Index("ix_group_members_user", "user_id"),)

    group_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Assignment(Base):
    """Назначение приложения пользователю или группе.

    Назначение только открывает приложение в каталоге пользователя и создаёт
    уведомление. Оно никогда не запускает загрузку или установку.
    """

    __tablename__ = "assignments"
    __table_args__ = (
        CheckConstraint(
            "(user_id is not null and group_id is null) or (user_id is null and group_id is not null)",
            name="ck_assignments_target",
        ),
        Index("ix_assignments_user", "user_id", "revoked_at"),
        Index("ix_assignments_group", "group_id", "revoked_at"),
        Index("ix_assignments_app", "app_id", "revoked_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    app_id: Mapped[str] = mapped_column(String(32), ForeignKey("apps.id", ondelete="CASCADE"))
    version_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("versions.id", ondelete="SET NULL"), nullable=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    group_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("groups.id", ondelete="CASCADE"), nullable=True
    )
    note: Mapped[str] = mapped_column(String(300), default="")
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class Device(Base):
    """Устройство клиента ARC.

    Устройство может быть привязано к аккаунту (по коду) или быть гостевым:
    гостевая регистрация создаётся автоматически при первом запуске клиента,
    без кода, и даёт доступ к каталогу и общим файлам.
    """

    __tablename__ = "devices"
    __table_args__ = (Index("ix_devices_user", "user_id", "revoked_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    is_guest: Mapped[bool] = mapped_column(Boolean, default=False)
    device_uid: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(100), default="")
    platform: Mapped[str] = mapped_column(String(30), default="windows")
    client_version: Mapped[str] = mapped_column(String(40), default="")
    token_hash: Mapped[str] = mapped_column(String(64))
    consent_version: Mapped[str] = mapped_column(String(20), default="")
    heartbeat_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    registered_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    user: Mapped[User | None] = relationship("User", foreign_keys=[user_id], lazy="joined")

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None


class SharedFile(Base):
    """Файл, переданный через ARC: любой тип и размер, без привязки к каталогу."""

    __tablename__ = "shared_files"
    __table_args__ = (
        Index("ix_shared_files_created", "created_at"),
        Index("ix_shared_files_device", "uploaded_by_device_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    filename: Mapped[str] = mapped_column(String(160))
    title: Mapped[str] = mapped_column(String(200), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="", index=True)
    content_type: Mapped[str] = mapped_column(String(100), default="application/octet-stream")
    storage_key: Mapped[str] = mapped_column(String(200), default="")
    is_public: Mapped[bool] = mapped_column(Boolean, default=True)
    downloads: Mapped[int] = mapped_column(Integer, default=0)
    uploaded_by_user_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    uploaded_by_device_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    deleted_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class RegistrationCode(Base):
    __tablename__ = "registration_codes"
    __table_args__ = (Index("ix_registration_codes_user", "user_id", "expires_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[str] = mapped_column(String(32), ForeignKey("users.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    used_by_device_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class InstallEvent(Base):
    """Статус загрузки/установки, переданный клиентом после действия пользователя."""

    __tablename__ = "install_events"
    __table_args__ = (
        enum_check("status", InstallStatus, "ck_install_events_status"),
        Index("ix_install_events_device", "device_id", "created_at"),
        Index("ix_install_events_version", "version_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    device_id: Mapped[str] = mapped_column(String(32), ForeignKey("devices.id", ondelete="CASCADE"))
    version_id: Mapped[str] = mapped_column(String(32), ForeignKey("versions.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(30))
    detail: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class DownloadEvent(Base):
    """Факт ручной загрузки пользователем (только для вошедших пользователей)."""

    __tablename__ = "download_events"
    __table_args__ = (Index("ix_download_events_user", "user_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    version_id: Mapped[str] = mapped_column(String(32), ForeignKey("versions.id", ondelete="CASCADE"))
    device_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Favorite(Base):
    __tablename__ = "favorites"

    user_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    app_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("apps.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_user", "user_id", "read_at", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(String(32), ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(30), default="info")
    title: Mapped[str] = mapped_column(String(160))
    body: Mapped[str] = mapped_column(String(600), default="")
    link: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    read_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class Invite(Base):
    __tablename__ = "invites"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(254), index=True)
    role: Mapped[str] = mapped_column(String(16), default=Role.USER.value)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class DataDeletionRequest(Base):
    __tablename__ = "data_deletion_requests"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    email_snapshot: Mapped[str] = mapped_column(String(254), default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")
    note: Mapped[str] = mapped_column(String(500), default="")
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    processed_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class AuditMaintenance(Base):
    """Служебный флаг: пока строка есть, разрешено удаление старых записей аудита.

    Строка вставляется и удаляется в одной транзакции (см. ``arc.audit.maintenance``),
    поэтому другие подключения её не видят.
    """

    __tablename__ = "audit_maintenance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class AuditLog(Base):
    """Журнал аудита: только добавление, защищён триггерами БД и цепочкой хешей."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_created", "created_at"),
        Index("ix_audit_action", "action", "created_at"),
        Index("ix_audit_entity", "entity_type", "entity_id"),
    )

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_user_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    actor_email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    action: Mapped[str] = mapped_column(String(80))
    entity_type: Mapped[str] = mapped_column(String(50), default="")
    entity_id: Mapped[str] = mapped_column(String(64), default="")
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    prev_hash: Mapped[str] = mapped_column(String(64))
    entry_hash: Mapped[str] = mapped_column(String(64))

    @staticmethod
    def compute_hash(
        prev_hash: str,
        created_at: datetime,
        actor_user_id: str | None,
        action: str,
        entity_type: str,
        entity_id: str,
        details: dict[str, Any] | None,
    ) -> str:
        payload = {
            "prev": prev_hash,
            "at": created_at.astimezone(UTC).isoformat(),
            "actor": actor_user_id or "",
            "action": action,
            "entity_type": entity_type or "",
            "entity_id": entity_id or "",
            "details": details or {},
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Backup(Base):
    __tablename__ = "backups"
    __table_args__ = (
        enum_check("status", BackupStatus, "ck_backups_status"),
        Index("ix_backups_created", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(20), default="manual")  # manual | scheduled | pre_restore
    status: Mapped[str] = mapped_column(String(20), default=BackupStatus.CREATING.value)
    format_version: Mapped[int] = mapped_column(Integer, default=1)
    encrypted: Mapped[bool] = mapped_column(Boolean, default=False)
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    plaintext_sha256: Mapped[str] = mapped_column(String(64), default="")
    storage_key: Mapped[str] = mapped_column(String(200), default="")
    gdrive_file_id: Mapped[str] = mapped_column(String(120), default="")
    gdrive_folder_id: Mapped[str] = mapped_column(String(120), default="")
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    includes: Mapped[list[str]] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(String(500), default="")
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    uploaded_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class Job(Base):
    """Фоновая задача. Выполняется только отдельным worker-процессом."""

    __tablename__ = "jobs"
    __table_args__ = (
        enum_check("status", JobStatus, "ck_jobs_status"),
        Index("ix_jobs_queue", "status", "run_after"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default=JobStatus.QUEUED.value)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    run_after: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    locked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    locked_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_error: Mapped[str] = mapped_column(String(500), default="")
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    updated_by: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class Integration(Base):
    """Состояние интеграции. Секреты хранятся только в зашифрованном виде."""

    __tablename__ = "integrations"

    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(30), default="not_configured")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    secrets_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    account: Mapped[str] = mapped_column(String(254), default="")
    last_error: Mapped[str] = mapped_column(String(500), default="")
    connected_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class OAuthState(Base):
    __tablename__ = "oauth_states"

    state: Mapped[str] = mapped_column(String(64), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(40), default="google_drive")
    user_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"

    name: Mapped[str] = mapped_column(String(80), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    version: Mapped[str] = mapped_column(String(40), default="")


@event.listens_for(Base.metadata, "after_create")
def _create_audit_triggers(_metadata: MetaData, connection: Connection, **_kw: Any) -> None:
    for statement in create_statements(connection.dialect.name):
        connection.exec_driver_sql(statement)


@event.listens_for(Base.metadata, "before_drop")
def _drop_audit_triggers(_metadata: MetaData, connection: Connection, **_kw: Any) -> None:
    for statement in drop_statements(connection.dialect.name):
        connection.exec_driver_sql(statement)
