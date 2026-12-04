"""Конфигурация ARC.

Все секреты приходят только из переменных окружения (или ``.env`` для локальной
разработки). В production недопустимые значения приводят к отказу запуска, а не к
тихому переключению на небезопасные значения по умолчанию.
"""

from __future__ import annotations

import base64
import contextlib
import ipaddress
import json
import os
import secrets
from pathlib import Path
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["development", "test", "production"]

DEFAULT_PACKAGE_EXTENSIONS = (".msi", ".msix", ".msixbundle", ".exe", ".zip")
DEFAULT_SOURCE_EXTENSIONS = (".zip",)


class SettingsError(RuntimeError):
    """Конфигурация непригодна для запуска."""


def _env_file() -> str | None:
    return os.environ.get("ARC_ENV_FILE", ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Основные ---
    arc_env: Environment = "development"
    app_base_url: str = "http://127.0.0.1:8000"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"

    # --- Секреты ---
    secret_key: str = ""
    app_encryption_key: str = ""
    backup_encryption_key: str = ""

    # --- Данные ---
    database_url: str = ""
    allow_sqlite_in_production: bool = False
    storage_dir: Path = Path("data/storage")
    storage_quota_mb: int = 10240
    max_upload_mb: int = 0  # 0 — без искусственного предела (ограничивает только место на диске)

    # --- Сеть ---
    trusted_proxies: str = ""
    enable_hsts: bool = False
    cors_allowed_origins: str = ""

    # --- Раздача файлов ---
    public_download_base_url: str = ""
    use_x_accel_redirect: bool = False
    download_cache_seconds: int = 604800
    installer_app_slug: str = "arc-client"

    # --- Сессии ---
    session_cookie_name: str = "arc_session"
    session_ttl_hours: int = 12
    session_cookie_secure: str = "auto"

    # --- Антивирус ---
    av_scanner: Literal["none", "clamav"] = "none"
    clamav_host: str = "127.0.0.1"
    clamav_port: int = 3310
    clamav_timeout_seconds: int = 120

    # --- Google Drive ---
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""

    # --- CI ---
    ci_webhook_url: str = ""
    ci_webhook_secret: str = ""
    ci_provider_name: str = "ARC Builder"
    ci_build_timeout_hours: int = 6

    # --- Почта ---
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_starttls: bool = True

    # --- Фоновый обработчик ---
    worker_poll_seconds: float = 5.0

    # --- Производные значения (заполняются в finalize) ---
    trusted_proxy_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    cors_origins: tuple[str, ...] = ()
    cookie_secure: bool = False

    @field_validator("app_base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not (value.startswith("http://") or value.startswith("https://")):
            raise ValueError("APP_BASE_URL должен начинаться с http:// или https://")
        if "@" in value or "?" in value or "#" in value:
            raise ValueError("APP_BASE_URL не должен содержать учётные данные, query или fragment")
        return value

    @field_validator("max_upload_mb")
    @classmethod
    def _check_upload(cls, value: int) -> int:
        if not 0 <= value <= 1_048_576:
            raise ValueError("MAX_UPLOAD_MB должен быть в диапазоне 0..1048576 (0 — без предела)")
        return value

    @field_validator("storage_quota_mb")
    @classmethod
    def _check_quota(cls, value: int) -> int:
        if value < 0:
            raise ValueError("STORAGE_QUOTA_MB не может быть отрицательным")
        return value

    @field_validator("session_ttl_hours")
    @classmethod
    def _check_ttl(cls, value: int) -> int:
        if not 1 <= value <= 720:
            raise ValueError("SESSION_TTL_HOURS должен быть в диапазоне 1..720")
        return value

    @field_validator("ci_build_timeout_hours")
    @classmethod
    def _check_build_timeout(cls, value: int) -> int:
        if not 1 <= value <= 168:
            raise ValueError("CI_BUILD_TIMEOUT_HOURS должен быть в диапазоне 1..168")
        return value

    @field_validator("download_cache_seconds")
    @classmethod
    def _check_cache(cls, value: int) -> int:
        if not 0 <= value <= 31_536_000:
            raise ValueError("DOWNLOAD_CACHE_SECONDS должен быть в диапазоне 0..31536000")
        return value

    @property
    def is_production(self) -> bool:
        return self.arc_env == "production"

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def fernet(self) -> Fernet:
        return Fernet(self.app_encryption_key.encode("ascii"))

    @property
    def backup_key_bytes(self) -> bytes | None:
        if not self.backup_encryption_key:
            return None
        try:
            raw = base64.urlsafe_b64decode(self.backup_encryption_key.encode("ascii"))
        except Exception as exc:  # noqa: BLE001
            raise SettingsError("BACKUP_ENCRYPTION_KEY не является корректным base64") from exc
        if len(raw) != 32:
            raise SettingsError("BACKUP_ENCRYPTION_KEY должен декодироваться ровно в 32 байта")
        return raw

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def google_redirect_uri_effective(self) -> str:
        return self.google_redirect_uri or f"{self.app_base_url}/admin/integrations/google/callback"

    @property
    def ci_configured(self) -> bool:
        return bool(self.ci_webhook_url and self.ci_webhook_secret)

    @property
    def av_configured(self) -> bool:
        return self.av_scanner != "none"

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_from)

    @property
    def max_upload_bytes(self) -> int:
        """Предел тела запроса в байтах; при 0 — практически безграничный (1 ТиБ)."""
        if self.max_upload_mb <= 0:
            return 1 << 40
        return self.max_upload_mb * 1024 * 1024

    def finalize(self) -> Settings:
        """Проверяет согласованность настроек и готовит производные значения."""
        self.app_base_url = self.app_base_url.strip().rstrip("/")

        if not self.database_url:
            if self.is_production:
                raise SettingsError(
                    "DATABASE_URL обязателен в production. "
                    "SQLite без явного ALLOW_SQLITE_IN_PRODUCTION=true не используется."
                )
            self.database_url = f"sqlite:///{Path('data') / 'arc.db'}"

        if self.is_production and self.is_sqlite and not self.allow_sqlite_in_production:
            raise SettingsError(
                "В production нельзя молча использовать SQLite. Задайте DATABASE_URL "
                "или явно установите ALLOW_SQLITE_IN_PRODUCTION=true."
            )

        if self.is_production:
            if len(self.secret_key) < 32:
                raise SettingsError("SECRET_KEY в production должен содержать не менее 32 символов")
            if self.app_base_url.startswith("http://"):
                raise SettingsError("APP_BASE_URL в production должен использовать https://")
            if not self.storage_dir.is_absolute():
                raise SettingsError("STORAGE_DIR в production должен быть абсолютным путём")
            if not self.app_encryption_key:
                raise SettingsError("APP_ENCRYPTION_KEY обязателен в production")
        else:
            self._ensure_dev_secrets()

        if not self.app_encryption_key:
            raise SettingsError("APP_ENCRYPTION_KEY не задан")
        try:
            Fernet(self.app_encryption_key.encode("ascii"))
        except Exception as exc:  # noqa: BLE001
            raise SettingsError(
                "APP_ENCRYPTION_KEY должен быть ключом Fernet "
                "(44 символа base64). Сгенерируйте: python -c "
                '"from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"'
            ) from exc

        if self.google_configured and not self.backup_encryption_key:
            raise SettingsError(
                "Для Google Drive нужен BACKUP_ENCRYPTION_KEY: резервные копии шифруются до отправки."
            )
        if self.backup_encryption_key and self.backup_key_bytes is None:
            raise SettingsError("BACKUP_ENCRYPTION_KEY задан, но не декодируется в 32 байта")

        if self.ci_webhook_url and not self.ci_webhook_secret:
            raise SettingsError("При заданном CI_WEBHOOK_URL нужен CI_WEBHOOK_SECRET")

        self.trusted_proxy_networks = _parse_networks(self.trusted_proxies, "TRUSTED_PROXIES")
        self.cors_origins = tuple(
            o.strip().rstrip("/") for o in self.cors_allowed_origins.split(",") if o.strip()
        )
        if "*" in self.cors_origins:
            raise SettingsError("CORS_ALLOWED_ORIGINS не может содержать '*'")

        secure = self.session_cookie_secure.strip().lower()
        if secure in {"1", "true", "yes", "on"}:
            self.cookie_secure = True
        elif secure in {"0", "false", "no", "off"}:
            self.cookie_secure = False
        elif secure == "auto":
            self.cookie_secure = self.app_base_url.startswith("https://")
        else:
            raise SettingsError("SESSION_COOKIE_SECURE: допустимо auto|true|false")

        if self.use_x_accel_redirect and self.public_download_base_url:
            raise SettingsError(
                "USE_X_ACCEL_REDIRECT и PUBLIC_DOWNLOAD_BASE_URL нельзя включать одновременно"
            )
        return self

    def _ensure_dev_secrets(self) -> None:
        """В разработке создаёт локальные секреты (не общие для всех установок)."""
        if self.secret_key and self.app_encryption_key:
            return
        if self.arc_env == "test":
            self.secret_key = self.secret_key or secrets.token_urlsafe(48)
            self.app_encryption_key = self.app_encryption_key or Fernet.generate_key().decode("ascii")
            return
        path = Path("data") / "dev-secrets.json"
        data: dict[str, str] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                data = {}
        changed = False
        if not self.secret_key:
            if "secret_key" not in data:
                data["secret_key"] = secrets.token_urlsafe(48)
                changed = True
            self.secret_key = data["secret_key"]
        if not self.app_encryption_key:
            if "app_encryption_key" not in data:
                data["app_encryption_key"] = Fernet.generate_key().decode("ascii")
                changed = True
            self.app_encryption_key = data["app_encryption_key"]
        if changed:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2), "utf-8")
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)


def _parse_networks(value: str, name: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    result: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in (part.strip() for part in value.split(",")):
        if not item:
            continue
        try:
            result.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise SettingsError(f"{name}: некорректный адрес или сеть {item!r}") from exc
    return tuple(result)


def load_settings() -> Settings:
    try:
        return Settings().finalize()  # type: ignore[return-value]
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, SettingsError):
            raise
        raise SettingsError(f"Некорректная конфигурация: {exc}") from exc
