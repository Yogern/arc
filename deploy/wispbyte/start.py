#!/usr/bin/env python3
"""Единая точка входа ARC для хостинга Wispbyte.

Панель запускает один основной процесс, поэтому здесь в одном дереве процессов:

1. проверка версии Python, установленных зависимостей и свободного места на диске;
2. миграции базы данных (``alembic upgrade head``);
3. фоновый обработчик задач (``python -m arc.worker``);
4. веб-сервер (``uvicorn arc.main:app``).

Запуск (команда запуска в панели): ``python deploy/wispbyte/start.py``

Скрипт не требует прав суперпользователя и не меняет систему: он только
подготавливает каталоги данных, применяет миграции и следит за процессами.
"""

from __future__ import annotations

import base64
import importlib.metadata
import importlib.util
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

LOG = "[arc]"
UVICORN_LOG_LEVELS = frozenset({"critical", "error", "warning", "info", "debug", "trace"})
WORKER_STABLE_SECONDS = 300.0
STOP_TIMEOUT_SECONDS = 20.0
MIN_PYTHON = (3, 11)
LOW_DISK_MB = 150
# Модуль → пакет: без них сервер не запустится, а сообщение об ошибке импорта непонятно.
REQUIRED_MODULES = (
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("sqlalchemy", "sqlalchemy"),
    ("alembic", "alembic"),
    ("pydantic", "pydantic"),
    ("pydantic_settings", "pydantic-settings"),
    ("jinja2", "jinja2"),
    ("multipart", "python-multipart"),
    ("argon2", "argon2-cffi"),
    ("cryptography", "cryptography"),
    ("asn1crypto", "asn1crypto"),
    ("httpx", "httpx"),
    ("segno", "segno"),
    ("olefile", "olefile"),
    ("pefile", "pefile"),
    ("defusedxml", "defusedxml"),
    # Транзитивные: без них импорт сервера падает с непонятным сообщением.
    ("opentelemetry", "opentelemetry-api"),
    ("anyio", "anyio"),
    ("h11", "h11"),
    ("click", "click"),
    ("markupsafe", "MarkupSafe"),
    ("mako", "Mako"),
    ("pydantic_core", "pydantic-core"),
    ("cffi", "cffi"),
    ("typing_extensions", "typing-extensions"),
    ("certifi", "certifi"),
    ("httpcore", "httpcore"),
    ("idna", "idna"),
)


def say(message: str) -> None:
    print(f"{LOG} {message}", flush=True)


def fail(message: str) -> SystemExit:
    print(f"{LOG} ОШИБКА: {message}", file=sys.stderr, flush=True)
    return SystemExit(1)


def find_root() -> Path:
    """Корень проекта: ближайший каталог с ``pyproject.toml`` и пакетом ``arc``."""
    here = Path(__file__).resolve()
    for candidate in (here.parent, *here.parents):
        if (candidate / "pyproject.toml").is_file() and (candidate / "arc" / "main.py").is_file():
            return candidate
    raise fail("не найден корень проекта ARC (нужны pyproject.toml и arc/main.py)")


def check_python() -> None:
    if sys.version_info < MIN_PYTHON:
        raise fail(
            f"нужен Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} или новее, " f"а запущен {sys.version.split()[0]}"
        )


def _pinned_versions(path: Path) -> dict[str, str]:
    """Точные версии ``name==version`` из ``requirements.txt``."""
    pins: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return pins
    for line in lines:
        stripped = line.split("#", 1)[0].strip()
        if not stripped or stripped.startswith("-") or "==" not in stripped:
            continue
        name, _, version = stripped.partition("==")
        name = name.split("[", 1)[0].strip()
        if name and version.strip():
            pins[name] = version.strip()
    return pins


def check_dependencies(root: Path) -> None:
    """Понятное сообщение, если панель не установила зависимости или поставила другие версии."""
    missing = [package for module, package in REQUIRED_MODULES if importlib.util.find_spec(module) is None]
    if missing:
        raise fail(
            "не установлены зависимости: " + ", ".join(missing) + ". "
            "Установите их командой `pip install -r requirements.txt` "
            "(на панели Wispbyte — Startup → Additional Python Packages или REQUIREMENTS_FILE)"
        )
    mismatched = []
    for name, wanted in _pinned_versions(root / "requirements.txt").items():
        try:
            installed = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        if installed != wanted:
            mismatched.append(f"{name} {installed} (в requirements.txt {wanted})")
    if mismatched:
        say("внимание: версии зависимостей не совпадают с requirements.txt: " + ", ".join(mismatched))
        say("перезапустите сервер, чтобы панель переустановила зависимости")
    _check_opentelemetry()


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = []
    for chunk in version.split(".")[:2]:
        digits = "".join(char for char in chunk if char.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _check_opentelemetry() -> None:
    """FastAPI 0.165.1 не работает с opentelemetry-api 1.46+: каждая страница отдаёт 500."""
    try:
        installed = importlib.metadata.version("opentelemetry-api")
    except importlib.metadata.PackageNotFoundError:
        return
    if _version_tuple(installed) >= (1, 46):
        raise fail(
            f"установлен opentelemetry-api {installed}, с которым FastAPI не работает: все страницы "
            "отдают 500. Нужен opentelemetry-api 1.45.x из requirements.txt — выполните "
            "`pip install -r requirements.txt` (на панели Wispbyte — перезапуск с REQUIREMENTS_FILE)"
        )


def report_disk(root: Path) -> None:
    """Свободное место: на бесплатном тарифе его мало, и об этом лучше знать заранее."""
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return
    megabyte = 1024 * 1024
    free_mb = usage.free / megabyte
    say(f"диск: свободно {free_mb:.0f} МБ из {usage.total / megabyte:.0f} МБ")
    if free_mb < LOW_DISK_MB:
        say("внимание: на диске мало места — загрузки и резервные копии могут не поместиться")


def env_file(root: Path) -> Path:
    """Файл с настройками: ``ARC_ENV_FILE`` или ``.env`` в корне проекта."""
    custom = os.environ.get("ARC_ENV_FILE", "").strip()
    return Path(custom) if custom else root / ".env"


def _env_keys(path: Path) -> set[str]:
    """Ключи, которые уже заданы в файле настроек (пустые значения тоже считаются)."""
    keys: set[str] = set()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return keys
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        keys.add(stripped.split("=", 1)[0].strip().upper())
    return keys


def ensure_secrets(root: Path) -> None:
    """Одноразово создаёт недостающие секреты в ``.env`` (только при ``ARC_AUTO_SECRETS=1``).

    Удобно на хостинге, где нет обычной командной строки. Секреты записываются
    в файл один раз: повторный запуск их не меняет.
    """
    if os.environ.get("ARC_ENV", "development").strip().lower() != "production":
        return
    if os.environ.get("ARC_AUTO_SECRETS", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return

    path = env_file(root)
    defined = _env_keys(path) | {key.upper() for key in os.environ}
    generators = {
        "SECRET_KEY": lambda: secrets.token_urlsafe(48),
        "APP_ENCRYPTION_KEY": _new_fernet_key,
        "BACKUP_ENCRYPTION_KEY": lambda: base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
    }
    missing = [name for name in generators if name not in defined]
    if not missing:
        return

    lines = ["", "# Создано автоматически при первом запуске (ARC_AUTO_SECRETS=1)."]
    for name in missing:
        value = generators[name]()
        os.environ[name] = value
        lines.append(f"{name}={value}")
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(path, 0o600)
    except OSError as exc:
        raise fail(f"не удалось записать секреты в {path}: {exc}") from exc
    say(f"созданы секреты ({', '.join(missing)}) и записаны в {path}")
    say("сохраните резервную копию этого файла: без ключей не расшифровать TOTP и OAuth-токены")


def _new_fernet_key() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode("ascii")


def prepare_environment(root: Path) -> dict[str, str]:
    """Окружение для дочерних процессов и самого скрипта."""
    os.chdir(root)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    ensure_secrets(root)

    production = os.environ.get("ARC_ENV", "development").strip().lower() == "production"
    storage = os.environ.get("STORAGE_DIR", "").strip()
    if production and storage and not Path(storage).is_absolute():
        # В production путь к хранилищу должен быть абсолютным: панель может
        # запускать процесс из другого каталога.
        absolute = (root / storage).resolve()
        os.environ["STORAGE_DIR"] = str(absolute)
        say(f"STORAGE_DIR задан относительно проекта: {absolute}")

    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(root) + (os.pathsep + existing if existing else "")
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("ARC_ENV_FILE", str(env_file(root)))
    return env


def load_settings():
    """Настройки приложения: ошибка конфигурации останавливает запуск сразу."""
    from arc.config import SettingsError
    from arc.config import load_settings as load

    try:
        return load()
    except SettingsError as exc:
        raise fail(str(exc)) from exc


def ensure_directories(root: Path, settings) -> None:
    """Каталоги, без которых не запустятся хранилище и SQLite."""
    from sqlalchemy.engine import make_url

    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    url = make_url(settings.database_url)
    if url.drivername.startswith("sqlite") and url.database and url.database != ":memory:":
        database = Path(url.database)
        if not database.is_absolute():
            database = root / database
        database.parent.mkdir(parents=True, exist_ok=True)


def listen_port(settings) -> int:
    """Порт веб-сервера: ``PORT``, затем ``SERVER_PORT`` панели, затем настройка приложения."""
    for name in ("PORT", "SERVER_PORT"):
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            port = int(raw)
        except ValueError as exc:
            raise fail(f"переменная {name}={raw!r} не является числом") from exc
        if not 1 <= port <= 65535:
            raise fail(f"переменная {name}={port} вне диапазона 1..65535")
        return port
    return int(settings.port)


def run_step(name: str, command: list[str], env: dict[str, str], root: Path) -> int:
    shown = command[2:] if command[1:2] == ["-m"] else command[1:]
    say(f"{name}: {' '.join(shown)}")
    result = subprocess.run(command, cwd=root, env=env, check=False)
    if result.returncode != 0:
        raise fail(f"{name} завершился с кодом {result.returncode}")
    return result.returncode


def bootstrap_owner(env: dict[str, str], root: Path) -> None:
    """Первый владелец: ``ARC_OWNER_EMAIL`` и ``ARC_OWNER_PASSWORD`` в переменных панели."""
    email = env.get("ARC_OWNER_EMAIL", "").strip()
    password = env.get("ARC_OWNER_PASSWORD", "")
    if not email or not password:
        return
    command = [sys.executable, "-m", "arc.cli", "create-owner", "--email", email]
    say("создание первого владельца")
    result = subprocess.run(command, cwd=root, env=env, check=False)
    if result.returncode == 0:
        say("владелец создан: удалите ARC_OWNER_EMAIL и ARC_OWNER_PASSWORD из настроек панели")
    elif result.returncode == 1:
        say("владелец уже существует — параметры ARC_OWNER_* можно удалить")
    else:
        raise fail(f"не удалось создать владельца (код {result.returncode})")


def uvicorn_command(settings, port: int) -> list[str]:
    log_level = (os.environ.get("LOG_LEVEL", "") or settings.log_level).strip().lower()
    if log_level not in UVICORN_LOG_LEVELS:
        say(f"LOG_LEVEL={log_level!r} не поддерживается uvicorn, использую info")
        log_level = "info"
    forwarded = (
        os.environ.get("ARC_FORWARDED_ALLOW_IPS", "").strip()
        or settings.trusted_proxies.strip()
        or "127.0.0.1"
    )
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "arc.main:app",
        "--host",
        os.environ.get("ARC_BIND_HOST", "").strip() or "0.0.0.0",
        "--port",
        str(port),
        "--log-level",
        log_level,
        "--proxy-headers",
        "--forwarded-allow-ips",
        forwarded,
    ]
    if os.environ.get("ARC_ACCESS_LOG", "1").strip().lower() in {"0", "false", "no", "off"}:
        command.append("--no-access-log")
    return command


def stop_process(process: subprocess.Popen | None, name: str) -> None:
    if process is None or process.poll() is not None:
        return
    say(f"останавливаю {name} (pid {process.pid})")
    process.terminate()
    try:
        process.wait(timeout=STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        say(f"{name} не завершился за {STOP_TIMEOUT_SECONDS:.0f} с — принудительно")
        process.kill()
        process.wait()


def supervise(server_command: list[str], worker_command: list[str], env: dict[str, str], root: Path) -> int:
    """Запускает веб-сервер и фоновый обработчик, перезапускает обработчик при сбое."""
    stopping = False

    def handle(signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True
        say(f"получен сигнал {signum}, завершаю работу")

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handle)

    worker: subprocess.Popen | None = None
    worker_started = 0.0
    worker_failures = 0
    worker_restart_at = 0.0
    server = subprocess.Popen(server_command, cwd=root, env=env)
    say(f"веб-сервер запущен (pid {server.pid})")
    try:
        while not stopping and server.poll() is None:
            now = time.monotonic()
            if worker is None and now >= worker_restart_at:
                worker = subprocess.Popen(worker_command, cwd=root, env=env)
                worker_started = now
                say(f"фоновый обработчик запущен (pid {worker.pid})")
            elif worker is not None and worker.poll() is not None:
                code = worker.returncode
                if now - worker_started >= WORKER_STABLE_SECONDS:
                    worker_failures = 0
                worker_failures += 1
                delay = min(60.0, float(2 ** min(worker_failures, 6)))
                worker_restart_at = now + delay
                say(f"фоновый обработчик завершился с кодом {code}; перезапуск через {delay:.0f} с")
                worker = None
            time.sleep(0.5)
    finally:
        stop_process(server, "веб-сервер")
        stop_process(worker, "фоновый обработчик")

    if stopping:
        say("остановлено")
        return 0
    code = server.returncode
    say(f"веб-сервер завершился с кодом {code}")
    return code if code else 1


def start_console(settings) -> None:
    """Интерактивная консоль рядом с сервером: help, status, create-admin, release…

    Консоль работает в отдельном потоке и не мешает веб-серверу. Если интерактивного
    ввода нет (облачный хостинг без терминала), консоль не запускается.
    """
    if os.environ.get("ARC_CONSOLE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return
    try:
        interactive = sys.stdin.isatty()
    except (AttributeError, ValueError):
        interactive = False
    if not interactive:
        return

    import threading

    def loop() -> None:
        try:
            from arc.console import Console

            Console(settings=settings).run()
        except Exception as exc:  # noqa: BLE001 — консоль не должна останавливать сервер
            say(f"консоль остановлена: {exc}")

    threading.Thread(target=loop, name="arc-console", daemon=True).start()
    say("консоль управления включена: введите help для списка команд")


def main() -> int:
    check_python()
    root = find_root()
    check_dependencies(root)
    env = prepare_environment(root)
    settings = load_settings()
    ensure_directories(root, settings)
    port = listen_port(settings)

    say(f"ARC {settings.arc_env}, Python {sys.version.split()[0]}, каталог {root}")
    say(f"база данных: {'SQLite' if settings.is_sqlite else 'PostgreSQL'}; хранилище: {settings.storage_dir}")
    say(f"веб-сервер: порт {port}, публичный адрес {settings.app_base_url}")
    report_disk(root)

    run_step("миграции", [sys.executable, "-m", "alembic", "upgrade", "head"], env, root)
    run_step("проверка конфигурации", [sys.executable, "-m", "arc.cli", "check-config"], env, root)
    bootstrap_owner(env, root)

    start_console(settings)

    server_command = uvicorn_command(settings, port)
    worker_command = [sys.executable, "-m", "arc.worker"]
    try:
        return supervise(server_command, worker_command, env, root)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
