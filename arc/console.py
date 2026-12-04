"""Интерактивная консоль ARC: команды с однозначным ответом и мастер администратора.

Каждая команда завершается вердиктом: ``[УСПЕХ]`` или ``[ОШИБКА]`` с объяснением
и подсказкой, что ввести дальше. Консоль работает рядом с сервером (в отдельном
потоке) или отдельно: ``python -m arc.console``.
"""

from __future__ import annotations

import difflib
import getpass
import shlex
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from arc import __version__
from arc import audit as audit_service
from arc.config import Settings, SettingsError, load_settings
from arc.constants import AppStatus, Role, VersionStatus
from arc.db import build_engine, build_session_factory
from arc.files import active_files, delete_shared_file
from arc.models import App, Device, SharedFile, User, Version
from arc.releases import quick_release_path
from arc.security import hash_password, validate_password_strength
from arc.settings_store import SettingsStore
from arc.storage import Storage

OK = "[УСПЕХ]"
FAIL = "[ОШИБКА]"
HINT = "[ПОДСКАЗКА]"

ROLE_NAMES = {
    Role.OWNER.value: "владелец (все права)",
    Role.EDITOR.value: "редактор каталога (приложения, версии, файлы)",
}


class CommandError(Exception):
    """Команда не выполнена: сообщение и подсказка показываются пользователю."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


class UsageError(CommandError):
    """Неверные аргументы команды."""


class Console:
    """Обработчик команд консоли. Состояние базы читается на каждую команду."""

    def __init__(
        self,
        *,
        out: TextIO | None = None,
        stdin: TextIO | None = None,
        settings: Settings | None = None,
        password_reader: Callable[[str], str] | None = None,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        self.out: TextIO = out if out is not None else sys.stdout
        self.stdin = stdin
        self._settings = settings
        self._password_reader = password_reader
        self._on_exit = on_exit
        self._engine: Any = None
        self._factory: Any = None
        self._storage: Storage | None = None
        self._store: SettingsStore | None = None
        self.commands: dict[str, Callable[[list[str]], str]] = {
            "help": self.cmd_help,
            "status": self.cmd_status,
            "admin-guide": self.cmd_admin_guide,
            "create-admin": self.cmd_create_admin,
            "admins": self.cmd_admins,
            "users": self.cmd_users,
            "apps": self.cmd_apps,
            "release": self.cmd_release,
            "files": self.cmd_files,
            "delete-file": self.cmd_delete_file,
            "devices": self.cmd_devices,
            "check": self.cmd_check,
            "audit": self.cmd_audit,
            "exit": self.cmd_exit,
        }
        self.aliases = {"quit": "exit", "q": "exit", "выход": "exit", "помощь": "help", "?": "help"}
        self.descriptions: dict[str, tuple[str, str, str]] = {
            "help": ("help [команда]", "список команд или подробная справка по команде", ""),
            "status": ("status", "состояние сервера: версия, база, хранилище, счётчики", ""),
            "admin-guide": (
                "admin-guide",
                "очень подробная пошаговая инструкция по созданию администратора",
                "",
            ),
            "create-admin": (
                "create-admin [--email <адрес>] [--password <пароль>] [--name <имя>] [--role owner|editor]",
                "мастер создания администратора (по шагам, с проверкой каждого ответа)",
                "Без аргументов задаёт вопросы по шагам. С аргументами создаёт сразу — "
                "пароль в аргументах виден в истории команд, поэтому для ручного ввода "
                "используйте форму без аргументов.",
            ),
            "admins": ("admins", "список администраторов и их ролей", ""),
            "users": ("users", "список всех пользователей", ""),
            "apps": ("apps", "список приложений каталога и последних версий", ""),
            "release": (
                "release <slug> <версия> <путь к файлу> [что нового]",
                "выпустить обновление приложения: версия сразу публикуется",
                "Пример: release arc-client 0.4.1 /opt/arc/arc-client.exe «Исправления»\n"
                "Приложение arc-client создаётся автоматически, если его ещё нет.",
            ),
            "files": ("files", "список общих файлов", ""),
            "delete-file": ("delete-file <id>", "удалить общий файл по идентификатору", ""),
            "devices": ("devices", "список устройств клиентов (гостевых и привязанных)", ""),
            "check": ("check", "проверка конфигурации и подключения к базе", ""),
            "audit": ("audit", "проверка цепочки хешей журнала аудита", ""),
            "exit": ("exit", "закрыть консоль (сервер продолжает работать)", ""),
        }

    # --- Вывод ---

    def say(self, text: str = "") -> None:
        print(text, file=self.out)

    def ok(self, text: str) -> None:
        self.say(f"{OK} {text}")

    def fail(self, text: str, hint: str = "") -> None:
        self.say(f"{FAIL} {text}")
        if hint:
            self.say(f"{HINT} {hint}")

    # --- Доступ к базе и хранилищу ---

    @property
    def settings(self) -> Settings:
        if self._settings is None:
            try:
                self._settings = load_settings()
            except SettingsError as exc:
                raise CommandError(f"Не удалось прочитать конфигурацию: {exc}") from exc
        return self._settings

    def session(self) -> Session:
        if self._factory is None:
            settings = self.settings
            self._engine = build_engine(settings)
            self._factory = build_session_factory(self._engine)
        return self._factory()

    @property
    def storage(self) -> Storage:
        if self._storage is None:
            settings = self.settings
            self._storage = Storage(settings.storage_dir, settings.storage_quota_mb * 1024 * 1024)
        return self._storage

    @property
    def store(self) -> SettingsStore:
        if self._store is None:
            self._store = SettingsStore(self.settings)
        return self._store

    # --- Ввод ---

    def read_line(self, prompt: str) -> str:
        self.out.write(prompt)
        self.out.flush()
        if self.stdin is not None:
            line = self.stdin.readline()
            if not line:
                raise EOFError
            self.out.write(line if line.endswith("\n") else line + "\n")
            return line.strip()
        line = sys.stdin.readline()
        if not line:
            raise EOFError
        return line.strip()

    def read_password(self, prompt: str) -> str:
        if self._password_reader is not None:
            return self._password_reader(prompt)
        if self.stdin is not None:
            return self.read_line(prompt)
        return getpass.getpass(prompt)

    # --- Разбор и выполнение ---

    def execute(self, line: str) -> bool:
        """Выполняет одну строку. Возвращает False, если консоль должна закрыться."""
        text = (line or "").strip()
        if not text or text.startswith("#"):
            return True
        try:
            parts = shlex.split(text)
        except ValueError as exc:
            self.fail(
                f"Не удалось разобрать строку: {exc}",
                'Проверьте кавычки. Пример: release demo 1.0.1 /srv/demo.zip "Что нового"',
            )
            return True
        name = parts[0].lower()
        name = self.aliases.get(name, name)
        handler = self.commands.get(name)
        if handler is None:
            similar = difflib.get_close_matches(name, list(self.commands) + list(self.aliases), n=3)
            message = f"Неизвестная команда «{parts[0]}»."
            if similar:
                message += " Похожие команды: " + ", ".join(similar) + "."
            self.fail(message, "Введите help, чтобы увидеть список всех команд.")
            return True
        try:
            verdict = handler(parts[1:])
        except UsageError as exc:
            usage = self.descriptions.get(name, ("", "", ""))[0]
            self.fail(str(exc), f"Правильный вид команды: {usage}" if usage else "")
            return True
        except CommandError as exc:
            self.fail(str(exc), exc.hint)
            return True
        except SQLAlchemyError as exc:
            first = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
            self.fail(
                f"Ошибка базы данных: {first}",
                "Проверьте, что база доступна и схема создана (миграции выполняются при запуске сервера).",
            )
            return True
        except EOFError:
            self.say()
            self.fail("Ввод прерван: команда не выполнена.")
            return True
        except Exception as exc:  # noqa: BLE001 — консоль не должна падать из-за команды
            self.fail(f"Непредвиденная ошибка: {type(exc).__name__}: {exc}")
            return True
        if verdict:
            self.ok(verdict)
        return name != "exit"

    def run(self) -> None:
        """Цикл чтения команд до EOF или команды exit."""
        self.say(f"ARC {__version__} — консоль управления. Введите help для списка команд.")
        while True:
            try:
                line = self.read_line("arc> ")
            except EOFError:
                self.say()
                return
            except KeyboardInterrupt:
                self.say()
                continue
            if not self.execute(line):
                return

    # --- Команды ---

    def cmd_help(self, args: list[str]) -> str:
        if args:
            name = self.aliases.get(args[0].lower(), args[0].lower())
            entry = self.descriptions.get(name)
            if entry is None or name not in self.commands:
                raise CommandError(
                    f"Команды «{args[0]}» нет. Введите help без аргументов, чтобы увидеть список."
                )
            usage, short, details = entry
            self.say(f"Команда: {usage}")
            self.say(f"Что делает: {short}")
            if details:
                for line in details.splitlines():
                    self.say(line)
            self.say("Ответ консоли: строка [УСПЕХ] или [ОШИБКА] с объяснением и подсказкой.")
            return f"Справка по команде {name} показана."
        self.say("Команды консоли ARC:")
        for _name, (usage, short, _details) in self.descriptions.items():
            self.say(f"  {usage}")
            self.say(f"      {short}")
        self.say("Подробнее о команде: help <команда>")
        self.say("Каждая команда отвечает строкой [УСПЕХ] или [ОШИБКА] с подсказкой, что делать дальше.")
        return "Список команд показан."

    def cmd_exit(self, _args: list[str]) -> str:
        if self._on_exit is not None:
            self._on_exit()
        return "Консоль закрыта. Сервер продолжает работать."

    def cmd_status(self, _args: list[str]) -> str:
        settings = self.settings
        usage = self.storage.usage(refresh=True)
        with self.session() as db:
            users = int(db.execute(select(func.count()).select_from(User)).scalar_one())
            admins = int(
                db.execute(
                    select(func.count())
                    .select_from(User)
                    .where(User.role.in_([Role.OWNER.value, Role.EDITOR.value]))
                ).scalar_one()
            )
            apps = int(db.execute(select(func.count()).select_from(App)).scalar_one())
            published = int(
                db.execute(
                    select(func.count())
                    .select_from(Version)
                    .where(Version.status == VersionStatus.PUBLISHED.value)
                ).scalar_one()
            )
            files = int(
                db.execute(
                    select(func.count()).select_from(SharedFile).where(SharedFile.deleted_at.is_(None))
                ).scalar_one()
            )
            devices = int(db.execute(select(func.count()).select_from(Device)).scalar_one())
            guests = int(
                db.execute(
                    select(func.count()).select_from(Device).where(Device.is_guest.is_(True))
                ).scalar_one()
            )
        quota = f"{usage.quota_bytes / (1024 * 1024):.0f} МБ" if usage.quota_bytes else "без квоты"
        self.say(f"ARC {__version__}")
        self.say(f"  Адрес:            {settings.app_base_url}")
        self.say(f"  Окружение:        {settings.arc_env}")
        self.say(f"  База данных:      {'SQLite' if settings.is_sqlite else 'PostgreSQL'}")
        self.say(f"  Хранилище:        {settings.storage_dir}")
        self.say(
            f"  Занято:           {usage.used_bytes / (1024 * 1024):.1f} МБ "
            f"из {quota}, свободно на диске {usage.free_bytes / (1024 * 1024):.0f} МБ"
        )
        self.say(
            f"  Лимит загрузки:   {'без предела' if settings.max_upload_mb == 0 else str(settings.max_upload_mb) + ' МБ'}"
        )
        self.say(f"  Пользователи:     {users} (администраторов: {admins})")
        self.say(f"  Приложения:       {apps} (опубликовано версий: {published})")
        self.say(f"  Общие файлы:      {files}")
        self.say(f"  Устройства:       {devices} (гостевых: {guests})")
        return "Состояние сервера получено."

    def cmd_check(self, _args: list[str]) -> str:
        settings = self.settings
        with self.session() as db:
            users = int(db.execute(select(func.count()).select_from(User)).scalar_one())
            owners = int(
                db.execute(
                    select(func.count()).select_from(User).where(User.role == Role.OWNER.value)
                ).scalar_one()
            )
        self.say(f"  Окружение:        {settings.arc_env}")
        self.say(f"  Базовый URL:      {settings.app_base_url}")
        self.say(f"  База данных:      {'SQLite' if settings.is_sqlite else 'PostgreSQL'}")
        self.say(f"  Хранилище:        {settings.storage_dir}")
        self.say(f"  Пользователей:    {users} (владельцев: {owners})")
        if owners == 0:
            self.say("  Владельца ещё нет: выполните create-admin (подробности: admin-guide).")
        return "Конфигурация корректна, база данных доступна."

    def cmd_audit(self, _args: list[str]) -> str:
        with self.session() as db:
            ok, checked, message = audit_service.verify_chain(db)
        self.say(f"  {message}. Проверено записей: {checked}.")
        if not ok:
            raise CommandError("Цепочка хешей журнала аудита нарушена.")
        return "Журнал аудита в порядке."

    def cmd_admins(self, _args: list[str]) -> str:
        with self.session() as db:
            users = list(
                db.execute(
                    select(User)
                    .where(User.role.in_([Role.OWNER.value, Role.EDITOR.value, Role.VIEWER.value]))
                    .order_by(User.created_at)
                ).scalars()
            )
            if not users:
                raise CommandError(
                    "Администраторов пока нет.",
                    "Создайте первого: create-admin. Подробная инструкция: admin-guide.",
                )
            for user in users:
                self.say(
                    f"  {user.email:<32} {user.role:<8} "
                    f"{'активен' if user.is_active else 'отключён':<9} "
                    f"{'MFA' if user.mfa_enabled else 'без MFA':<8} создан {self._date(user.created_at)}"
                )
        return f"Администраторов: {len(users)}."

    def cmd_users(self, _args: list[str]) -> str:
        with self.session() as db:
            users = list(db.execute(select(User).order_by(User.created_at)).scalars())
            if not users:
                raise CommandError("Пользователей пока нет.", "Создайте администратора: create-admin.")
            for user in users:
                self.say(f"  {user.email:<32} {user.role:<8} {'активен' if user.is_active else 'отключён'}")
        return f"Пользователей: {len(users)}."

    def cmd_apps(self, _args: list[str]) -> str:
        with self.session() as db:
            apps = list(db.execute(select(App).order_by(App.slug)).scalars())
            if not apps:
                raise CommandError(
                    "Приложений пока нет.",
                    "Создайте приложение в панели или выпустите обновление: release <slug> <версия> <файл>.",
                )
            for app in apps:
                latest = db.execute(
                    select(Version)
                    .where(Version.app_id == app.id, Version.status == VersionStatus.PUBLISHED.value)
                    .order_by(Version.published_at.desc())
                    .limit(1)
                ).scalar_one_or_none()
                version = latest.version if latest else "нет версии"
                self.say(f"  {app.slug:<24} {app.status:<12} {version:<14} {app.name}")
        return f"Приложений: {len(apps)}."

    def cmd_release(self, args: list[str]) -> str:
        if len(args) < 3:
            raise UsageError("Команда release требует три аргумента: slug приложения, версию и путь к файлу.")
        slug, version_text, path = args[0], args[1], args[2]
        changelog = " ".join(args[3:]).strip()
        settings = self.settings
        with self.session() as db:
            app = db.execute(select(App).where(App.slug == slug)).scalar_one_or_none()
            if app is None:
                if slug != settings.installer_app_slug:
                    known = [row[0] for row in db.execute(select(App.slug).order_by(App.slug)).all()]
                    hint = "Доступные slug: " + ", ".join(known) if known else "Приложений ещё нет."
                    raise CommandError(f"Приложение «{slug}» не найдено.", hint)
                app = App(
                    slug=slug,
                    name="ARC Client",
                    summary="Клиент ARC для Windows",
                    category="Системные",
                    publisher="ARC",
                    is_system=True,
                    status=AppStatus.DRAFT.value,
                )
                db.add(app)
                db.flush()
                self.say(f"  Приложение «{slug}» создано автоматически.")
            try:
                version = quick_release_path(
                    app,
                    version_text,
                    Path(path),
                    db=db,
                    storage=self.storage,
                    settings=settings,
                    store=self.store,
                    changelog=changelog,
                )
            except Exception as exc:  # noqa: BLE001 — сообщение показываем как ошибку команды
                db.rollback()
                if exc.__class__.__name__ == "CatalogError":
                    raise CommandError(str(exc)) from exc
                raise
            db.commit()
            artifact = version.artifact
            self.say(f"  Приложение: {app.name} ({app.slug})")
            self.say(f"  Версия:     {version.version}")
            if artifact is not None:
                self.say(f"  Файл:       {artifact.filename}, {artifact.size} байт")
                self.say(f"  SHA-256:    {artifact.sha256}")
            self.say("  Версия опубликована и сразу доступна клиентам.")
        return f"Обновление {slug} {version.version} выпущено."

    def cmd_files(self, _args: list[str]) -> str:
        with self.session() as db:
            files = active_files(db, limit=200)
            if not files:
                raise CommandError("Общих файлов пока нет.")
            for record in files:
                access = "публичный" if record.is_public else "закрытый"
                self.say(
                    f"  {record.id}  {record.size:>12} байт  {access:<9} "
                    f"{self._date(record.created_at)}  {record.filename}"
                )
        return f"Общих файлов: {len(files)}."

    def cmd_delete_file(self, args: list[str]) -> str:
        if len(args) != 1:
            raise UsageError("Команда delete-file требует один аргумент: идентификатор файла.")
        with self.session() as db:
            record = db.get(SharedFile, args[0])
            if record is None or record.deleted_at is not None:
                raise CommandError(
                    f"Файл «{args[0]}» не найден.", "Посмотрите идентификаторы командой files."
                )
            name = record.filename
            delete_shared_file(db, self.storage, record)
            db.commit()
        return f"Файл «{name}» удалён."

    def cmd_devices(self, _args: list[str]) -> str:
        with self.session() as db:
            devices = list(db.execute(select(Device).order_by(Device.registered_at.desc())).scalars())
            if not devices:
                raise CommandError("Устройств пока нет: ни один клиент ещё не запускался.")
            for device in devices:
                kind = "гость" if device.is_guest else "аккаунт"
                state = "отозвано" if device.revoked_at else "активно"
                seen = self._date(device.last_seen_at) if device.last_seen_at else "не подключалось"
                self.say(
                    f"  {device.id}  {kind:<8} {state:<9} v{device.client_version or '—':<8} "
                    f"{seen:<16} {device.name or 'без имени'}"
                )
        return f"Устройств: {len(devices)}."

    # --- Администратор ---

    def cmd_admin_guide(self, _args: list[str]) -> str:
        base = self.settings.app_base_url
        self.say(
            f"""ПОДРОБНАЯ ИНСТРУКЦИЯ: КАК СОЗДАТЬ АДМИНИСТРАТОРА ARC

Зачем это нужно
  Администратор управляет каталогом: добавляет приложения, выпускает обновления,
  загружает и удаляет файлы, управляет пользователями и настройками. Без него
  панель управления недоступна. Первого администратора создают из консоли
  сервера — это делается один раз.

Какие бывают роли
  owner  — владелец: все права, включая настройки, роли и резервные копии.
  editor — редактор каталога: приложения, версии, файлы, назначения.

Что понадобится
  1) адрес электронной почты — он будет логином для входа;
  2) пароль: не менее 12 символов, минимум 5 разных символов, не из числа
     распространённых и не содержащий часть адреса почты;
  3) доступ к консоли сервера (терминал, где запущен ARC).

Шаг 1. Откройте консоль
  Если сервер запущен в терминале, консоль уже работает в нём: после строки
  «ARC … — консоль управления» появляется приглашение arc>.
  Если сервер запущен без терминала, откройте консоль отдельно:
      python -m arc.console

Шаг 2. Введите команду мастера и нажмите Enter
      create-admin
  (Можно сразу с параметрами: create-admin --email admin@example.org --role owner,
   но пароль в таком виде попадёт в историю команд. Для ручного ввода параметры
   не нужны.)

Шаг 3. Ответьте на вопросы мастера
  1) Адрес электронной почты — например, admin@example.org
  2) Отображаемое имя — как показывать вас в панели (можно оставить пустым)
  3) Пароль — вводится скрыто, символы на экране не отображаются
  4) Повтор пароля — чтобы исключить опечатку
  5) Роль — owner (владелец) или editor (редактор)
  6) Подтверждение — введите «да»

Шаг 4. Дождитесь ответа консоли
  [УСПЕХ] Администратор <адрес> создан.   ← всё готово
  [ОШИБКА] …                               ← прочитайте причину и подсказку,
                                            исправьте и повторите create-admin

Шаг 5. Войдите в панель управления
  Откройте в браузере: {base}/login
  Введите адрес и пароль, которые только что задали.

Шаг 6. Защитите вход
  Панель может потребовать настроить двухфакторную аутентификацию (MFA):
  {base}/account/mfa/setup — следуйте подсказкам на странице.

Как добавить второго администратора
  Выполните create-admin ещё раз и укажите другой адрес почты. Роль owner даёт
  все права, editor — только работу с каталогом и файлами.

Как проверить, что всё получилось
      admins     — список администраторов и их ролей
      status     — общее состояние сервера

Частые ошибки и что делать
  «Пользователь с таким адресом уже существует»
      Этот адрес уже занят. Укажите другой адрес.
  «Пароль не подходит: …»
      Причина указана в сообщении: увеличьте длину, добавьте разные символы,
      не используйте часть адреса почты.
  «Пароли не совпадают»
      Повторите ввод пароля; при скрытом вводе легко ошибиться.
  «Неизвестная команда»
      Проверьте раскладку клавиатуры и введите help — список всех команд.
  В панели пишет «Владелец уже создан»
      Это сообщение относится к веб-панели. Через консоль можно создать
      дополнительного администратора.

Быстрый вариант для автоматизации
      create-admin --email admin@example.org --password 'Длинный-Пароль-2026!' \\
                   --name 'Администратор' --role owner"""
        )
        return "Инструкция по созданию администратора показана."

    def cmd_create_admin(self, args: list[str]) -> str:
        options = self._parse_admin_options(args)
        # Полностью неинтерактивный режим: адрес и пароль переданы аргументами.
        automatic = bool(options.get("email") and options.get("password"))
        self.say("МАСТЕР СОЗДАНИЯ АДМИНИСТРАТОРА ARC")
        if not automatic:
            self.say("  Пошаговая инструкция: admin-guide. Отмена на любом шаге: Ctrl+C.")
        try:
            email = options.get("email") or self._ask_email()
            name = options.get("name")
            if name is None:
                name = "" if automatic else self._ask_name()
            password = options.get("password")
            if password is None:
                password = self._ask_password(email)
            role = options.get("role") or (Role.OWNER.value if automatic else self._ask_role())
            if role not in ROLE_NAMES:
                raise CommandError(f"Неизвестная роль «{role}».", "Допустимые роли: owner, editor.")
            with self.session() as db:
                existing = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
                if existing is not None:
                    raise CommandError(
                        f"Пользователь с адресом {email} уже существует (роль: {existing.role}).",
                        "Укажите другой адрес. Роль существующего пользователя меняется в панели.",
                    )
                owners = int(
                    db.execute(
                        select(func.count()).select_from(User).where(User.role == Role.OWNER.value)
                    ).scalar_one()
                )
                if role == Role.OWNER.value and owners > 0:
                    self.say(
                        f"  Внимание: владелец уже есть ({owners}). Будет создан дополнительный владелец."
                    )
                if not automatic and not options.get("yes"):
                    answer = self.read_line(f"  Создать администратора {role} {email}? [да/нет]: ").lower()
                    if answer not in {"да", "д", "yes", "y"}:
                        raise CommandError(
                            "Создание отменено пользователем.",
                            "Повторите create-admin, когда будете готовы.",
                        )
                problems = validate_password_strength(password, email)
                if problems:
                    raise CommandError("Пароль не подходит: " + " ".join(problems))
                user = User(
                    email=email,
                    display_name=(name or "").strip()[:120],
                    password_hash=hash_password(password),
                    role=role,
                    is_active=True,
                )
                db.add(user)
                db.flush()
                audit_service.record(
                    db,
                    action="user.admin_created",
                    actor=user,
                    entity_type="user",
                    entity_id=user.id,
                    details={"method": "console", "role": role},
                )
                db.commit()
        except EOFError:
            raise CommandError(
                "Ввод прерван: администратор не создан.",
                "Повторите create-admin и введите все ответы до конца.",
            ) from None
        base = self.settings.app_base_url
        self.say(f"  Адрес:  {email}")
        self.say(f"  Роль:   {role} — {ROLE_NAMES[role]}")
        self.say(f"  Вход:   {base}/login")
        self.say("  После входа настройте MFA, если панель попросит об этом.")
        return f"Администратор {email} создан."

    def _parse_admin_options(self, args: list[str]) -> dict[str, str]:
        options: dict[str, str] = {}
        known = {"--email": "email", "--password": "password", "--name": "name", "--role": "role"}
        index = 0
        while index < len(args):
            key = args[index]
            if key == "--yes":
                options["yes"] = "1"
                index += 1
                continue
            field = known.get(key)
            if field is None:
                raise UsageError(
                    f"Неизвестный параметр «{key}». Допустимы: --email, --password, --name, --role, --yes."
                )
            if index + 1 >= len(args):
                raise UsageError(f"Параметр {key} требует значения.")
            options[field] = args[index + 1]
            index += 2
        if "email" in options:
            options["email"] = options["email"].strip().lower()
            if "@" not in options["email"] or len(options["email"]) > 254:
                raise CommandError(
                    f"Адрес «{options['email']}» не похож на электронную почту.",
                    "Пример: create-admin --email admin@example.org",
                )
        return options

    def _ask_email(self) -> str:
        for _attempt in range(5):
            self.say("  Шаг 1 из 5. Адрес электронной почты")
            self.say("      Это логин для входа в панель. Пример: admin@example.org")
            value = self.read_line("  Введите адрес: ").strip().lower()
            if "@" in value and "." in value.split("@", 1)[1] and len(value) <= 254:
                return value
            self.fail(
                f"Адрес «{value or '(пусто)'}» не похож на электронную почту.",
                "Введите адрес вида admin@example.org или нажмите Ctrl+C для отмены.",
            )
        raise CommandError("Слишком много неверных попыток ввода адреса.")

    def _ask_name(self) -> str:
        self.say("  Шаг 2 из 5. Отображаемое имя (необязательно)")
        self.say("      Как показывать вас в панели. Можно оставить пустым и нажать Enter.")
        return self.read_line("  Введите имя: ").strip()[:120]

    def _ask_password(self, email: str) -> str:
        for _attempt in range(5):
            self.say("  Шаг 3 из 5. Пароль")
            self.say("      Требования: не менее 12 символов, минимум 5 разных символов,")
            self.say("      не из числа распространённых, не содержит часть адреса почты.")
            self.say("      Символы при вводе не отображаются — это нормально.")
            first = self.read_password("  Пароль: ")
            second = self.read_password("  Повторите пароль: ")
            if first != second:
                self.fail("Пароли не совпадают.", "Введите пароль и повтор ещё раз.")
                continue
            problems = validate_password_strength(first, email)
            if problems:
                self.fail("Пароль не подходит: " + " ".join(problems))
                continue
            return first
        raise CommandError("Слишком много неверных попыток ввода пароля.")

    def _ask_role(self) -> str:
        self.say("  Шаг 4 из 5. Роль")
        self.say("      owner  — владелец: все права, включая настройки и роли")
        self.say("      editor — редактор каталога: приложения, версии, файлы")
        for _attempt in range(5):
            value = self.read_line("  Введите роль [owner]: ").strip().lower() or Role.OWNER.value
            if value in ROLE_NAMES:
                return value
            self.fail(f"Роли «{value}» нет.", "Введите owner или editor.")
        raise CommandError("Слишком много неверных попыток ввода роли.")

    @staticmethod
    def _date(value: datetime | None) -> str:
        if value is None:
            return "—"
        return value.strftime("%Y-%m-%d %H:%M")


def main() -> int:
    console = Console()
    try:
        console.run()
    except KeyboardInterrupt:
        console.say()
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
