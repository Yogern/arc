"""Служба сборщика: конфигурация, история заданий, обработчик и HTTP-сервер."""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import signal
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import __version__, server
from .config import Config, ConfigError, load_config
from .jobs import QueueFull, Registry, Worker, parse_webhook
from .util import format_duration, format_size

logger = logging.getLogger("builder")


class Service:
    """Состояние сборщика, доступное HTTP-серверу."""

    def __init__(self, config: Config) -> None:
        self.config = replace(config, admin_password=ensure_admin_password(config))
        self.started_at = time.monotonic()
        self.registry = Registry(self.config.history_path, self.config.history_size)
        self.worker = Worker(self.config, self.registry)

    def prepare(self) -> None:
        """Готовит каталоги и историю. Вызывается один раз перед запуском."""
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.config.work_root.mkdir(parents=True, exist_ok=True)
        for leftover in self.config.work_root.iterdir():
            # Задания после перезапуска не возобновляются: токены ARC уже недействительны.
            if leftover.is_dir():
                shutil.rmtree(leftover, ignore_errors=True)
            else:
                leftover.unlink(missing_ok=True)
        self.registry.load()

    # --- Данные для страниц и API ---

    def health(self) -> dict[str, Any]:
        counts = self.registry.counts()
        return {
            "status": "ok",
            "version": __version__,
            "worker": self.worker.alive(),
            "queued": counts["queued"],
            "running": counts["running"],
        }

    def info(self) -> dict[str, Any]:
        config = self.config
        return {
            "version": __version__,
            "uptime": format_duration(time.monotonic() - self.started_at),
            "counts": self.registry.counts(),
            "arc_base_url": config.arc_base_url,
            "public_url": config.public_url,
            "allow_scripts": config.allow_scripts,
            "script_timeout": config.script_timeout,
            "limits": {
                "source_bytes": config.max_source_bytes,
                "unpacked_bytes": config.max_unpacked_bytes,
                "result_bytes": config.max_result_bytes,
                "max_files": config.max_files,
                "script_memory_bytes": config.script_memory_bytes,
            },
        }

    def jobs(self, limit: int | None = None) -> list[dict[str, Any]]:
        return [self._public(job) for job in self.registry.recent(limit)]

    def job(self, job_id: str) -> dict[str, Any] | None:
        job = self.registry.get(job_id)
        return self._public(job) if job is not None else None

    def _public(self, job: Any) -> dict[str, Any]:
        return job.to_public(self.config.job_url(job.id))

    # --- Приём заданий ---

    def accept(self, payload: Any) -> tuple[dict[str, Any], int]:
        """Проверяет задание ARC и ставит его в очередь."""
        task = parse_webhook(payload, self.config)
        if not self.worker.has_room():
            raise QueueFull
        job, created = self.worker.submit(task)
        logger.info(
            "Задание %s: %s %s (%s)",
            job.id,
            job.app_slug or "приложение",
            job.version,
            "принято" if created else "повтор, уже выполняется",
        )
        return {"ok": True, "job_id": job.id, "build_id": job.build_id, "status": job.status}, (
            202 if created else 200
        )


def ensure_admin_password(config: Config) -> str:
    """Пароль страницы заданий: из переменной, из файла или новый случайный."""
    if config.admin_password:
        return config.admin_password
    path = config.password_path
    try:
        existing = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        existing = ""
    except OSError as exc:
        raise ConfigError(f"не удалось прочитать пароль администратора из {path}: {exc}") from exc
    if existing:
        logger.info("Пароль администратора хранится в %s", path)
        return existing
    password = secrets.token_urlsafe(18)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(password + "\n", encoding="ascii")
        os.chmod(path, 0o600)
    except OSError as exc:
        raise ConfigError(f"не удалось создать пароль администратора в {path}: {exc}") from exc
    logger.warning("Создан пароль администратора: %s", password)
    logger.warning("Он сохранён в %s — смените его через ARC_BUILDER_PASSWORD", path)
    return password


class _Formatter(logging.Formatter):
    """Короткая строка журнала: уровень показывается только у предупреждений и ошибок."""

    def format(self, record: logging.LogRecord) -> str:
        stamp = time.strftime("%H:%M:%S", time.localtime(record.created))
        level = "" if record.levelno < logging.WARNING else f" {record.levelname}:"
        return f"{stamp} [builder]{level} {record.getMessage()}"


def main(root: Path) -> int:
    """Запуск сборщика. Возвращает код завершения процесса."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger().handlers[0].setFormatter(_Formatter())

    try:
        config = load_config(root)
        service = Service(config)
        service.prepare()
        httpd = server.BuilderHTTPServer(config.host, config.port, service)
    except ConfigError as exc:
        print(f"[builder] ОШИБКА: {exc}", file=sys.stderr, flush=True)
        return 1
    except OSError as exc:
        print(
            f"[builder] ОШИБКА: не удалось запустить сервер на {config.host}:{config.port}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    stop = threading.Event()

    def handle(signum: int, _frame: object) -> None:
        logger.info("Получен сигнал %s, завершаю работу", signum)
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handle)

    service.worker.start()
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.5}, name="arc-builder-http", daemon=True
    )
    thread.start()

    logger.info("ARC Builder %s, Python %s", __version__, sys.version.split()[0])
    logger.info("Слушаю %s:%s, основной сервер ARC: %s", config.host, config.port, config.arc_base_url)
    logger.info(
        "Лимиты: исходники %s, распаковка %s, результат %s, файлов %s",
        format_size(config.max_source_bytes),
        format_size(config.max_unpacked_bytes),
        format_size(config.max_result_bytes),
        config.max_files,
    )
    logger.info(
        "Сценарии сборки %s",
        f"разрешены (лимит {config.script_timeout:g} с, память {format_size(config.script_memory_bytes)})"
        if config.allow_scripts
        else "запрещены",
    )
    logger.info("Страница заданий: http://%s:%s/ (имя admin)", config.host, config.port)

    try:
        while not stop.wait(timeout=1.0):
            pass
    except KeyboardInterrupt:  # pragma: no cover - на случай среды без сигналов
        pass

    httpd.shutdown()
    httpd.server_close()
    service.worker.stop()
    logger.info("Сборщик остановлен")
    return 0
