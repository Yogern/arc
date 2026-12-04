"""Настройки владельца: безопасные основные и понятные расширенные.

Значения хранятся в БД (``settings``), валидируются на сервере. Параметры,
отключающие TLS, авторизацию, проверки прав или защиту загрузок, отсутствуют.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from arc.config import Settings
from arc.constants import DEFAULT_CATEGORIES, RegistrationMode
from arc.models import Setting, User
from arc.packages.inspect import EXTENSION_TYPES

CATEGORY_RE = re.compile(r"^[\w\s\-/().+,]{1,40}$", re.UNICODE)


@dataclass(frozen=True)
class SettingDef:
    key: str
    title: str
    description: str
    kind: str  # bool | int | choice | list | categories
    default: Any
    group: str
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[tuple[str, str], ...] = ()
    advanced: bool = False
    depends_on: str = ""

    def coerce(self, raw: Any) -> Any:
        """Преобразует значение из формы и проверяет его. Бросает ValueError."""
        if self.kind == "bool":
            if isinstance(raw, bool):
                return raw
            return str(raw).strip().lower() in {"1", "true", "on", "yes", "да"}
        if self.kind == "int":
            try:
                value = int(str(raw).strip())
            except (TypeError, ValueError) as exc:
                raise ValueError("Ожидается целое число") from exc
            if self.minimum is not None and value < self.minimum:
                raise ValueError(f"Минимальное значение — {self.minimum}")
            if self.maximum is not None and value > self.maximum:
                raise ValueError(f"Максимальное значение — {self.maximum}")
            return value
        if self.kind == "choice":
            value = str(raw).strip()
            allowed = {code for code, _label in self.choices}
            if value not in allowed:
                raise ValueError("Недопустимое значение")
            return value
        if self.kind == "list":
            if isinstance(raw, list | tuple):
                items = [str(item).strip().lower() for item in raw]
            else:
                items = [part.strip().lower() for part in re.split(r"[,\s]+", str(raw))]
            items = [item for item in items if item]
            allowed = set(self.choices and {code for code, _ in self.choices} or EXTENSION_TYPES)
            invalid = [item for item in items if item not in allowed]
            if invalid:
                raise ValueError(f"Недопустимые значения: {', '.join(invalid)}")
            if not items:
                raise ValueError("Нужно выбрать хотя бы одно значение")
            return items
        if self.kind == "categories":
            if isinstance(raw, list | tuple):
                items = [str(item).strip() for item in raw]
            else:
                items = [part.strip() for part in re.split(r"[,\n]+", str(raw))]
            items = [item for item in items if item]
            if not items:
                raise ValueError("Нужна хотя бы одна категория")
            if len(items) > 50:
                raise ValueError("Не больше 50 категорий")
            for item in items:
                if not CATEGORY_RE.match(item):
                    raise ValueError(f"Недопустимое название категории: {item!r}")
            return list(dict.fromkeys(items))
        raise ValueError("Неизвестный тип параметра")


def _definitions(settings: Settings) -> dict[str, SettingDef]:
    max_upload = settings.max_upload_mb or 1_048_576
    session_max = settings.session_ttl_hours
    return {
        defn.key: defn
        for defn in (
            SettingDef(
                key="catalog.categories",
                title="Категории каталога",
                description="Список категорий, доступных при создании карточки приложения.",
                kind="categories",
                default=list(DEFAULT_CATEGORIES),
                group="Каталог",
            ),
            SettingDef(
                key="catalog.default_sort",
                title="Сортировка по умолчанию",
                description="Как упорядочен каталог, если посетитель не выбрал сортировку.",
                kind="choice",
                default="new",
                group="Каталог",
                choices=(
                    ("new", "Сначала новые"),
                    ("updated", "По дате обновления"),
                    ("name", "По названию"),
                ),
            ),
            SettingDef(
                key="catalog.page_size",
                title="Приложений на странице",
                description="Размер страницы списка. Большие значения увеличивают время ответа.",
                kind="int",
                default=12,
                group="Каталог",
                minimum=6,
                maximum=60,
                advanced=True,
            ),
            SettingDef(
                key="uploads.max_size_mb",
                title="Максимальный размер загрузки, МБ",
                description=(
                    "Верхняя граница задаётся переменной MAX_UPLOAD_MB и не может быть превышена. "
                    "Уменьшение ускоряет проверку и экономит место."
                ),
                kind="int",
                default=min(512, max_upload),
                group="Загрузки",
                minimum=1,
                maximum=max_upload,
            ),
            SettingDef(
                key="uploads.allowed_extensions",
                title="Разрешённые форматы пакетов",
                description="Форматы готовых Windows-пакетов. Проверяется содержимое, а не только расширение.",
                kind="list",
                default=list(EXTENSION_TYPES),
                group="Загрузки",
                choices=tuple((ext, ext) for ext in EXTENSION_TYPES),
            ),
            SettingDef(
                key="files.max_size_mb",
                title="Максимальный размер общего файла, МБ",
                description=(
                    "0 — без искусственного предела: файл ограничен только свободным местом "
                    "на диске сервера. Тип файла не ограничивается."
                ),
                kind="int",
                default=0,
                group="Загрузки",
                minimum=0,
                maximum=1_048_576,
            ),
            SettingDef(
                key="publishing.require_clean_av",
                title="Публиковать только после антивирусной проверки",
                description=(
                    "Пока параметр включён, версию нельзя опубликовать без статуса «угроз не найдено». "
                    "Если сканер не настроен, публикация будет заблокирована — отключите параметр "
                    "осознанно или подключите ClamAV."
                ),
                kind="bool",
                default=True,
                group="Публикация",
            ),
            SettingDef(
                key="publishing.auto_publish_ci",
                title="Автоматически публиковать сборки CI",
                description=(
                    "По умолчанию выключено. Автопубликация возможна только после успешной сборки, "
                    "проверки подписи и антивируса. Включайте, только если полностью доверяете конвейеру."
                ),
                kind="bool",
                default=False,
                group="Публикация",
                advanced=True,
                depends_on="CI_WEBHOOK_URL",
            ),
            SettingDef(
                key="security.registration_mode",
                title="Регистрация пользователей",
                description=(
                    "«Закрыта» — аккаунты создаёт владелец. «По приглашениям» — вход по одноразовой ссылке. "
                    "«Открыта» — самостоятельная регистрация на сайте."
                ),
                kind="choice",
                default=RegistrationMode.INVITE.value,
                group="Безопасность",
                choices=(
                    (RegistrationMode.CLOSED.value, "Закрыта"),
                    (RegistrationMode.INVITE.value, "По приглашениям"),
                    (RegistrationMode.OPEN.value, "Открыта"),
                ),
            ),
            SettingDef(
                key="security.require_mfa_for_admins",
                title="Требовать MFA от администраторов",
                description=(
                    "Администратор без настроенного MFA не сможет открыть панель. "
                    "Отключение снижает защиту учётной записи."
                ),
                kind="bool",
                default=True,
                group="Безопасность",
            ),
            SettingDef(
                key="security.session_ttl_hours",
                title="Срок действия сессии, часов",
                description="Сессия продлевается при активности. Меньший срок — меньше риск при краже cookie.",
                kind="int",
                default=min(12, session_max),
                group="Безопасность",
                minimum=1,
                maximum=session_max,
                advanced=True,
            ),
            SettingDef(
                key="privacy.ip_retention_days",
                title="Срок хранения IP-адресов, дней",
                description=(
                    "IP используется только для защиты входа и аудита. По истечении срока "
                    "worker удаляет IP из журнала аудита и сессий."
                ),
                kind="int",
                default=30,
                group="Приватность",
                minimum=1,
                maximum=365,
            ),
            SettingDef(
                key="privacy.audit_retention_days",
                title="Срок хранения аудита, дней",
                description="Журнал аудита нельзя изменить, но старые записи можно удалить отдельной командой.",
                kind="int",
                default=365,
                group="Приватность",
                minimum=30,
                maximum=3650,
                advanced=True,
            ),
            SettingDef(
                key="devices.heartbeat_interval_seconds",
                title="Интервал heartbeat клиента, секунд",
                description="Как часто зарегистрированный клиент сообщает, что он ещё запущен.",
                kind="int",
                default=300,
                group="Устройства",
                minimum=60,
                maximum=3600,
            ),
            SettingDef(
                key="devices.online_threshold_seconds",
                title="Порог статуса «подключено», секунд",
                description=(
                    "Устройство считается подключённым, если heartbeat был не раньше этого порога. "
                    "Статус не гарантирует присутствие человека за компьютером."
                ),
                kind="int",
                default=900,
                group="Устройства",
                minimum=120,
                maximum=86400,
            ),
            SettingDef(
                key="notifications.email_enabled",
                title="Отправлять уведомления на почту",
                description="Работает только при настроенном SMTP. Иначе уведомления видны только в аккаунте.",
                kind="bool",
                default=False,
                group="Уведомления",
                depends_on="SMTP_HOST",
            ),
            SettingDef(
                key="backups.schedule",
                title="Расписание резервных копий",
                description="Копии создаёт фоновый обработчик. Расписание работает, только если worker запущен.",
                kind="choice",
                default="off",
                group="Резервные копии",
                choices=(("off", "Выключено"), ("daily", "Ежедневно"), ("weekly", "Еженедельно")),
            ),
            SettingDef(
                key="backups.retention_count",
                title="Сколько копий хранить",
                description="При превышении лимита удаляются самые старые копии (включая отправленные в Google Drive).",
                kind="int",
                default=10,
                group="Резервные копии",
                minimum=1,
                maximum=100,
            ),
            SettingDef(
                key="backups.include_users",
                title="Включать список пользователей",
                description=(
                    "В копию попадают email, роль и статус аккаунтов — без паролей, MFA-секретов и токенов. "
                    "Отключите, если не хотите хранить персональные данные в копиях."
                ),
                kind="bool",
                default=True,
                group="Резервные копии",
            ),
            SettingDef(
                key="backups.upload_to_gdrive",
                title="Отправлять копии в Google Drive",
                description="Копии отправляются только если Google Drive подключён. Перед отправкой копия шифруется.",
                kind="bool",
                default=True,
                group="Резервные копии",
                depends_on="GOOGLE_CLIENT_ID",
            ),
        )
    }


class SettingsStore:
    """Доступ к настройкам с коротким кешем (5 секунд)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.definitions = _definitions(settings)
        self._cache: dict[str, tuple[float, Any]] = {}

    def default(self, key: str) -> Any:
        return self.definitions[key].default

    def get(self, db: Session, key: str) -> Any:
        defn = self.definitions.get(key)
        if defn is None:
            raise KeyError(key)
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached and now - cached[0] < 5:
            return cached[1]
        row = db.get(Setting, key)
        value = defn.default if row is None else row.value.get("v", defn.default)
        self._cache[key] = (now, value)
        return value

    def get_many(self, db: Session, keys: list[str]) -> dict[str, Any]:
        return {key: self.get(db, key) for key in keys}

    def set(self, db: Session, key: str, raw: Any, user: User | None) -> Any:
        defn = self.definitions[key]
        value = defn.coerce(raw)
        row = db.get(Setting, key)
        if row is None:
            row = Setting(key=key, value={"v": value}, updated_by=user.id if user else None)
            db.add(row)
        else:
            row.value = {"v": value}
            row.updated_by = user.id if user else None
        db.flush()
        self._cache[key] = (time.monotonic(), value)
        return value

    def invalidate(self) -> None:
        self._cache.clear()

    def all(self, db: Session) -> list[tuple[SettingDef, Any]]:
        return [(defn, self.get(db, key)) for key, defn in self.definitions.items()]

    def groups(self, db: Session) -> dict[str, list[tuple[SettingDef, Any]]]:
        grouped: dict[str, list[tuple[SettingDef, Any]]] = {}
        for defn, value in self.all(db):
            grouped.setdefault(defn.group, []).append((defn, value))
        return grouped


def list_categories(store: SettingsStore, db: Session) -> list[str]:
    return list(store.get(db, "catalog.categories"))
