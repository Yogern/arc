"""Конфигурация сборщика: переменные окружения и файл ``.env``.

Переменные панели хостинга имеют приоритет над файлом ``.env``. Секреты в файл
не записываются: сборщик хранит только автоматически созданный пароль
администратора в каталоге данных.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

MB = 1024 * 1024
ENV_PREFIX = "ARC_BUILDER_"
ENV_FILE_VARIABLE = "ARC_BUILDER_ENV_FILE"
DEFAULT_PORT = 8000
MIN_SECRET_LENGTH = 32
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-() ]*")
SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]*")


class ConfigError(RuntimeError):
    """Конфигурация непригодна для запуска."""


@dataclass(frozen=True)
class Config:
    root: Path
    host: str
    port: int
    webhook_secret: str
    arc_base_url: str
    public_url: str
    admin_password: str
    data_dir: Path
    max_source_bytes: int
    max_unpacked_bytes: int
    max_result_bytes: int
    max_files: int
    queue_size: int
    history_size: int
    script_timeout: float
    script_memory_bytes: int
    allow_scripts: bool
    access_log: bool

    @property
    def work_root(self) -> Path:
        return self.data_dir / "work"

    @property
    def history_path(self) -> Path:
        return self.data_dir / "jobs.json"

    @property
    def password_path(self) -> Path:
        return self.data_dir / "admin-password.txt"

    def job_url(self, job_id: str) -> str:
        """Ссылка на страницу задания на самом сборщике (для ARC)."""
        return f"{self.public_url}/jobs/{job_id}" if self.public_url else ""


def read_env_file(path: Path) -> dict[str, str]:
    """Простой разбор ``KEY=VALUE``: комментарии, ``export``, кавычки."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return values
    except OSError as exc:
        raise ConfigError(f"не удалось прочитать файл настроек {path}: {exc}") from exc
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        key, separator, raw = stripped.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ConfigError(f"{path}: строка {number} не похожа на KEY=VALUE")
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def _lookup(values: Mapping[str, str], name: str) -> str:
    return values.get(name, "").strip()


def _as_int(values: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = _lookup(values, name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name}={raw!r} не является целым числом") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name}={value} вне допустимого диапазона {low}..{high}")
    return value


def _as_float(values: Mapping[str, str], name: str, default: float, low: float, high: float) -> float:
    raw = _lookup(values, name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name}={raw!r} не является числом") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name}={value} вне допустимого диапазона {low:g}..{high:g}")
    return value


def _as_bool(values: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _lookup(values, name).lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name}={raw!r}: допустимо только 1/0, true/false, yes/no, on/off")


def _as_url(values: Mapping[str, str], name: str, *, required: bool) -> str:
    raw = _lookup(values, name).rstrip("/")
    if not raw:
        if required:
            raise ConfigError(f"не задана переменная {name}")
        return ""
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ConfigError(f"{name}={raw!r}: нужен адрес вида https://домен")
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError(f"{name}={raw!r}: укажите только схему и домен, без пути и учётных данных")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK_HOSTS:
        raise ConfigError(f"{name}={raw!r}: незашифрованный http допустим только для локального адреса")
    if parts.port is not None and not 1 <= parts.port <= 65535:
        raise ConfigError(f"{name}={raw!r}: недопустимый порт")
    return raw


def _port(values: Mapping[str, str]) -> int:
    """Порт: ``PORT``, затем ``SERVER_PORT`` панели, затем ``ARC_BUILDER_PORT``."""
    for name in ("PORT", "SERVER_PORT", f"{ENV_PREFIX}PORT"):
        raw = _lookup(values, name)
        if not raw:
            continue
        try:
            port = int(raw)
        except ValueError as exc:
            raise ConfigError(f"переменная {name}={raw!r} не является числом") from exc
        if not 1 <= port <= 65535:
            raise ConfigError(f"переменная {name}={port} вне диапазона 1..65535")
        return port
    return DEFAULT_PORT


def load_config(root: Path, environ: Mapping[str, str] | None = None) -> Config:
    """Собирает конфигурацию из ``.env`` и переменных окружения."""
    root = Path(root).resolve()
    panel = dict(os.environ if environ is None else environ)
    env_file = panel.get(ENV_FILE_VARIABLE, "").strip()
    path = Path(env_file) if env_file else root / ".env"
    values: dict[str, str] = {}
    values.update(read_env_file(path if path.is_absolute() else root / path))
    values.update(panel)

    secret = _lookup(values, f"{ENV_PREFIX}WEBHOOK_SECRET")
    if not secret:
        raise ConfigError(
            f"не задана переменная {ENV_PREFIX}WEBHOOK_SECRET — тот же секрет, что CI_WEBHOOK_SECRET "
            "на основном сервере ARC"
        )
    if len(secret) < MIN_SECRET_LENGTH:
        raise ConfigError(
            f"{ENV_PREFIX}WEBHOOK_SECRET должен содержать не менее {MIN_SECRET_LENGTH} символов"
        )

    data_dir = Path(_lookup(values, f"{ENV_PREFIX}DATA_DIR") or "data")
    if not data_dir.is_absolute():
        data_dir = root / data_dir

    max_source = _as_int(values, f"{ENV_PREFIX}MAX_SOURCE_MB", 96, 1, 4096)
    max_unpacked = _as_int(values, f"{ENV_PREFIX}MAX_UNPACKED_MB", 192, 1, 8192)
    max_result = _as_int(values, f"{ENV_PREFIX}MAX_RESULT_MB", 192, 1, 4096)

    return Config(
        root=root,
        # Слушать все интерфейсы: иначе прокси панели хостинга не достучится до сборщика.
        host=_lookup(values, f"{ENV_PREFIX}HOST") or "0.0.0.0",
        port=_port(values),
        webhook_secret=secret,
        arc_base_url=_as_url(values, f"{ENV_PREFIX}ARC_BASE_URL", required=True),
        public_url=_as_url(values, f"{ENV_PREFIX}PUBLIC_URL", required=False),
        admin_password=_lookup(values, f"{ENV_PREFIX}PASSWORD"),
        data_dir=data_dir,
        max_source_bytes=max_source * MB,
        max_unpacked_bytes=max_unpacked * MB,
        max_result_bytes=max_result * MB,
        max_files=_as_int(values, f"{ENV_PREFIX}MAX_FILES", 10_000, 1, 100_000),
        queue_size=_as_int(values, f"{ENV_PREFIX}QUEUE_SIZE", 8, 1, 64),
        history_size=_as_int(values, f"{ENV_PREFIX}HISTORY_SIZE", 100, 10, 1000),
        script_timeout=_as_float(values, f"{ENV_PREFIX}SCRIPT_TIMEOUT", 300.0, 5.0, 3600.0),
        script_memory_bytes=_as_int(values, f"{ENV_PREFIX}SCRIPT_MEMORY_MB", 320, 64, 2048) * MB,
        allow_scripts=_as_bool(values, f"{ENV_PREFIX}ALLOW_SCRIPTS", True),
        access_log=_as_bool(values, f"{ENV_PREFIX}ACCESS_LOG", True),
    )
