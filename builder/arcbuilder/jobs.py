"""Задания сборки: разбор webhook, история, очередь и фоновый обработчик.

Одно задание проходит четыре шага: скачать архив исходников, распаковать,
собрать результат по рецепту и отправить пакет обратно в ARC. Ошибка на любом
шаге не оставляет сборку в ARC висеть: сборщик сообщает о ней тем же
обратным вызовом, что и об успехе.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import queue
import re
import secrets
import shutil
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import archive
from .arcclient import ArcClient, ArcError
from .config import Config
from .recipes import BuildContext, BuildError, check_result_filename, run_recipe
from .util import format_size, iso_time, now

logger = logging.getLogger("builder")

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
SUPERSEDED = "superseded"
INTERRUPTED = "interrupted"
ACTIVE = frozenset({QUEUED, RUNNING})
MAX_LOG_LINES = 400
MAX_LOG_TAIL_LINES = 40
MAX_LOG_TAIL_CHARS = 4000
MIN_FREE_BYTES = 32 * 1024 * 1024
SHA256_RE = re.compile(r"[0-9a-f]{64}")


class WebhookError(ValueError):
    """Задание от ARC не прошло проверку. Код ответа возвращается сборщиком."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class QueueFull(RuntimeError):
    """Очередь заданий заполнена."""


class _Superseded(Exception):
    """Задание заменено повторным запросом ARC."""


@dataclass
class Job:
    """Задание в истории сборщика. Токены сюда не попадают."""

    id: str
    build_id: str
    app_slug: str
    app_name: str
    version: str
    source_filename: str
    source_size: int
    source_sha256: str
    result_filename: str
    status: str = QUEUED
    recipe: str = ""
    message: str = ""
    result_size: int = 0
    result_sha256: str = ""
    log: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=now)
    started_at: float = 0.0
    finished_at: float = 0.0
    fingerprint: str = ""

    def say(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S", time.localtime())
        self.log.append(f"{stamp} {line}"[:600])
        if len(self.log) > MAX_LOG_LINES:
            del self.log[: len(self.log) - MAX_LOG_LINES]

    @property
    def duration(self) -> float | None:
        if not self.started_at:
            return None
        return max(0.0, (self.finished_at or now()) - self.started_at)

    @property
    def log_tail(self) -> str:
        """Последние строки журнала для карточки сборки в ARC."""
        text = "\n".join(self.log[-MAX_LOG_TAIL_LINES:])
        return text[-MAX_LOG_TAIL_CHARS:]

    def to_public(self, run_url: str = "") -> dict[str, Any]:
        return {
            "id": self.id,
            "build_id": self.build_id,
            "app": {"slug": self.app_slug, "name": self.app_name},
            "version": self.version,
            "status": self.status,
            "recipe": self.recipe,
            "message": self.message,
            "source": {
                "filename": self.source_filename,
                "size": self.source_size,
                "sha256": self.source_sha256,
            },
            "result": {
                "filename": self.result_filename,
                "size": self.result_size,
                "sha256": self.result_sha256,
            },
            "created_at": iso_time(self.created_at),
            "started_at": iso_time(self.started_at),
            "finished_at": iso_time(self.finished_at),
            "duration_seconds": round(self.duration, 3) if self.duration is not None else None,
            "run_url": run_url,
            "log": list(self.log),
        }

    @classmethod
    def from_public(cls, data: Any) -> Job | None:
        """Восстанавливает задание из сохранённой истории."""
        try:
            app = data["app"]
            source = data["source"]
            result = data["result"]
            job = cls(
                id=str(data["id"]),
                build_id=str(data["build_id"]),
                app_slug=str(app["slug"]),
                app_name=str(app["name"]),
                version=str(data["version"]),
                source_filename=str(source["filename"]),
                source_size=int(source["size"]),
                source_sha256=str(source["sha256"]),
                result_filename=str(result["filename"]),
                status=str(data["status"]),
                recipe=str(data.get("recipe", "")),
                message=str(data.get("message", "")),
                result_size=int(result["size"]),
                result_sha256=str(result["sha256"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        job.log = [str(line)[:600] for line in data.get("log", []) if isinstance(line, str)][-MAX_LOG_LINES:]
        job.fingerprint = str(data.get("fingerprint", ""))
        for name in ("created_at", "started_at", "finished_at"):
            value = data.get(name)
            if isinstance(value, int | float):
                setattr(job, name, float(value))
        return job


@dataclass
class Task:
    """Задание в очереди: история для интерфейса и полный payload с токенами."""

    job: Job
    payload: dict[str, Any]


def _text(container: dict[str, Any], key: str, limit: int, *, required: bool = True) -> str:
    value = container.get(key)
    if not isinstance(value, str) or not value.strip():
        if required:
            raise WebhookError(400, f"поле {key} отсутствует или пустое")
        return ""
    if len(value) > limit:
        raise WebhookError(400, f"поле {key} длиннее {limit} символов")
    return value.strip()


def _section(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    if not isinstance(value, dict):
        raise WebhookError(400, f"поле {key} отсутствует или не является объектом")
    return value


def _arc_url(value: str, base: str, name: str) -> str:
    if not value.startswith(f"{base}/"):
        raise WebhookError(400, f"поле {name} должно указывать на основной сервер ARC ({base})")
    return value


def parse_webhook(payload: Any, config: Config) -> Task:
    """Проверяет подписанное задание ARC и готовит его к постановке в очередь."""
    if not isinstance(payload, dict):
        raise WebhookError(400, "ожидается объект JSON")
    base = config.arc_base_url
    build_id = _text(payload, "build_id", 64)
    version = _text(payload, "version", 60)
    result_filename = _text(payload, "result_filename", 200)
    app = _section(payload, "app")
    source = _section(payload, "source")
    callback = _section(payload, "callback")

    source_url = _arc_url(_text(source, "url", 500), base, "source.url")
    artifact_url = _arc_url(_text(callback, "artifact_url", 500), base, "callback.artifact_url")
    complete_url = _arc_url(_text(callback, "complete_url", 500), base, "callback.complete_url")
    source_token = _text(source, "token", 500)
    callback_token = _text(callback, "token", 500)
    sha256 = _text(source, "sha256", 64).lower()
    if not SHA256_RE.fullmatch(sha256):
        raise WebhookError(400, "поле source.sha256 должно содержать 64 шестнадцатеричных символа")
    size = source.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise WebhookError(400, "поле source.size должно быть неотрицательным целым числом")

    job = Job(
        id=secrets.token_hex(8),
        build_id=build_id,
        app_slug=_text(app, "slug", 100, required=False),
        app_name=_text(app, "name", 200, required=False),
        version=version,
        source_filename=_text(source, "filename", 200, required=False),
        source_size=size,
        source_sha256=sha256,
        result_filename=result_filename,
        fingerprint=hashlib.sha256(source_token.encode("utf-8")).hexdigest()[:16],
    )
    clean_payload = {
        "build_id": build_id,
        "app": {"slug": job.app_slug, "name": job.app_name},
        "version": version,
        "source": {
            "url": source_url,
            "header": _text(source, "header", 100),
            "token": source_token,
            "filename": job.source_filename,
            "sha256": sha256,
            "size": size,
        },
        "callback": {
            "artifact_url": artifact_url,
            "complete_url": complete_url,
            "header": _text(callback, "header", 100),
            "token": callback_token,
        },
        "result_filename": result_filename,
    }
    return Task(job=job, payload=clean_payload)


class Registry:
    """История заданий в памяти и на диске (последние ``limit`` записей)."""

    def __init__(self, path: Path, limit: int) -> None:
        self._path = path
        self._limit = limit
        self._lock = threading.RLock()
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._active: dict[str, str] = {}

    # --- Чтение ---

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def recent(self, limit: int | None = None) -> list[Job]:
        """Задания от новых к старым."""
        with self._lock:
            jobs = list(self._jobs.values())
        jobs.reverse()
        return jobs[:limit] if limit else jobs

    def active(self) -> list[Job]:
        with self._lock:
            return [self._jobs[job_id] for job_id in self._active.values() if job_id in self._jobs]

    def counts(self) -> dict[str, int]:
        with self._lock:
            counts = {status: 0 for status in (QUEUED, RUNNING, SUCCEEDED, FAILED, SUPERSEDED, INTERRUPTED)}
            for job in self._jobs.values():
                counts[job.status] = counts.get(job.status, 0) + 1
            counts["total"] = len(self._jobs)
            return counts

    def find_active(self, build_id: str) -> Job | None:
        with self._lock:
            job_id = self._active.get(build_id)
            return self._jobs.get(job_id) if job_id else None

    def is_superseded(self, job: Job) -> bool:
        with self._lock:
            return job.status == SUPERSEDED or self._active.get(job.build_id) != job.id

    # --- Изменение ---

    def submit(self, job: Job) -> Job | None:
        """Регистрирует новое задание.

        Возвращает уже выполняемое задание, если пришёл его дубликат (тот же
        ``build_id`` и тот же токен исходников). Повторный запрос с новым
        токеном заменяет текущее задание.
        """
        with self._lock:
            current_id = self._active.get(job.build_id)
            existing = self._jobs.get(current_id) if current_id else None
            if existing is not None and existing.fingerprint == job.fingerprint:
                return existing
            if existing is not None:
                self._supersede(existing)
            self._jobs[job.id] = job
            self._active[job.build_id] = job.id
            while len(self._jobs) > self._limit:
                old_id, old = self._jobs.popitem(last=False)
                if self._active.get(old.build_id) == old_id:
                    del self._active[old.build_id]
            self._save()
            return None

    def _supersede(self, job: Job) -> None:
        if job.status in ACTIVE:
            job.status = SUPERSEDED
            job.message = "Задание заменено повторным запросом ARC"
            job.finished_at = now()
        if self._active.get(job.build_id) == job.id:
            del self._active[job.build_id]

    def start(self, job: Job) -> None:
        with self._lock:
            job.status = RUNNING
            job.started_at = now()
            job.say("Задание принято в работу")
            self._save()

    def finish(self, job: Job) -> None:
        with self._lock:
            if job.status in ACTIVE:
                job.status = FAILED
                job.message = job.message or "Задание прервано"
            if not job.finished_at:
                job.finished_at = now()
            if self._active.get(job.build_id) == job.id:
                del self._active[job.build_id]
            self._save()

    def load(self) -> None:
        """Читает историю с диска. Незавершённые задания помечаются прерванными."""
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            logger.warning("История заданий не прочитана (%s): %s", self._path, exc)
            return
        if not isinstance(data, list):
            return
        with self._lock:
            self._jobs.clear()
            self._active.clear()
            for item in data:
                job = Job.from_public(item)
                if job is None:
                    continue
                if job.status in ACTIVE:
                    job.status = INTERRUPTED
                    job.message = "Сборщик был перезапущен до завершения задания"
                    job.finished_at = job.finished_at or now()
                self._jobs[job.id] = job
            while len(self._jobs) > self._limit:
                self._jobs.popitem(last=False)
            self._save()

    def _save(self) -> None:
        data = []
        for job in self._jobs.values():
            item = job.to_public()
            item["created_at"] = job.created_at
            item["started_at"] = job.started_at
            item["finished_at"] = job.finished_at
            item["fingerprint"] = job.fingerprint
            data.append(item)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, self._path)
        except OSError as exc:
            logger.warning("История заданий не сохранена: %s", exc)


class Worker:
    """Один фоновый поток: задания выполняются строго по одному."""

    def __init__(self, config: Config, registry: Registry) -> None:
        self._config = config
        self._registry = registry
        self._queue: queue.Queue[Task | None] = queue.Queue(maxsize=config.queue_size)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="arc-builder-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)
        self._thread.join(timeout)

    def has_room(self) -> bool:
        return not self._queue.full()

    def alive(self) -> bool:
        return self._thread.is_alive()

    def submit(self, task: Task) -> tuple[Job, bool]:
        """Ставит задание в очередь. Возвращает (задание, создано ли новое)."""
        job = task.job
        existing = self._registry.submit(job)
        if existing is not None:
            return existing, False
        try:
            self._queue.put_nowait(task)
        except queue.Full as exc:
            job.message = "Очередь сборщика заполнена"
            self._registry.finish(job)
            raise QueueFull from exc
        return job, True

    # --- Выполнение ---

    def _run(self) -> None:
        while True:
            task = self._queue.get()
            try:
                if task is None:
                    return
                self._process(task)
            except Exception:  # noqa: BLE001 — поток не должен падать ни при каких данных
                logger.exception("Непредвиденная ошибка обработчика")
            finally:
                self._queue.task_done()

    def _check_active(self, job: Job) -> None:
        if self._registry.is_superseded(job):
            raise _Superseded
        if self._stop.is_set():
            raise BuildError("сборка остановлена: сборщик выключается")

    def _process(self, task: Task) -> None:
        job = task.job
        if job.status != QUEUED:
            return
        self._registry.start(job)
        work = self._config.work_root / job.id
        client = ArcClient(self._config.arc_base_url)
        try:
            self._check_active(job)
            context = self._build(job, task, work, client)
            self._deliver(job, task, context, client)
            job.status = SUCCEEDED
            job.message = f"Собрано: {job.result_filename} ({format_size(job.result_size)})"
            job.say("Сборка завершена")
        except _Superseded:
            job.status = SUPERSEDED
            job.message = "Задание заменено повторным запросом ARC"
            job.say(job.message)
        except (BuildError, archive.ArchiveError, ArcError) as exc:
            self._fail(job, task, client, str(exc))
        except Exception as exc:  # noqa: BLE001 — любая ошибка превращается в понятный отчёт
            logger.exception("Задание %s: внутренняя ошибка", job.id)
            self._fail(job, task, client, f"внутренняя ошибка сборщика: {type(exc).__name__}: {exc}")
        finally:
            shutil.rmtree(work, ignore_errors=True)
            self._registry.finish(job)

    def _build(self, job: Job, task: Task, work: Path, client: ArcClient) -> BuildContext:
        config = self._config
        payload = task.payload
        source = payload["source"]
        result_filename = check_result_filename(payload["result_filename"])
        if job.source_size > config.max_source_bytes:
            raise BuildError(
                f"архив исходников ({format_size(job.source_size)}) больше лимита сборщика "
                f"{format_size(config.max_source_bytes)}. Увеличьте ARC_BUILDER_MAX_SOURCE_MB "
                "или загрузите архив меньшего размера."
            )
        free = archive.free_space(config.work_root)
        if 0 < free < config.max_source_bytes + MIN_FREE_BYTES:
            raise BuildError(
                f"на диске сборщика мало места: {format_size(free)}. Нужно не меньше "
                f"{format_size(config.max_source_bytes + MIN_FREE_BYTES)}"
            )
        work.mkdir(parents=True, exist_ok=False)
        source_zip = work / "source.zip"
        job.say(f"Скачивание исходников {job.source_filename or 'source.zip'}")
        size = client.download_source(
            source["url"],
            source["header"],
            source["token"],
            source_zip,
            max_bytes=config.max_source_bytes,
            expected_size=job.source_size,
            expected_sha256=job.source_sha256,
            cancelled=self._stop.is_set,
        )
        job.say(f"Исходники получены: {format_size(size)}, контрольная сумма совпала")

        files = archive.extract_zip(
            source_zip, work / "src", max_files=config.max_files, max_bytes=config.max_unpacked_bytes
        )
        source_zip.unlink(missing_ok=True)
        job.say(f"Распаковано файлов: {len(files)}")
        self._check_active(job)

        context = BuildContext(
            work_dir=work,
            source_dir=work / "src",
            out_dir=work / "out",
            tmp_dir=work / "tmp",
            result_filename=result_filename,
            files=files,
            max_result_bytes=config.max_result_bytes,
            allow_scripts=config.allow_scripts,
            script_timeout=config.script_timeout,
            script_memory_bytes=config.script_memory_bytes,
            build_id=job.build_id,
            app_slug=job.app_slug,
            app_name=job.app_name,
            version=job.version,
            log=job.say,
            cancelled=self._stop.is_set,
        )
        job.recipe = run_recipe(context)
        job.say(f"Рецепт: {job.recipe}")
        kind = archive.validate_package(
            context.out_path, result_filename, max_bytes=config.max_result_bytes, max_files=config.max_files
        )
        job.result_size = context.out_path.stat().st_size
        job.result_sha256 = archive.sha256_file(context.out_path)
        job.say(
            f"Результат: {result_filename} ({archive.KIND_LABELS.get(kind, kind)}, "
            f"{format_size(job.result_size)}), sha256 {job.result_sha256}"
        )
        return context

    def _deliver(self, job: Job, task: Task, context: BuildContext, client: ArcClient) -> None:
        callback = task.payload["callback"]
        self._check_active(job)
        job.say("Отправка пакета в ARC")
        reply = client.upload_artifact(
            callback["artifact_url"],
            callback["header"],
            callback["token"],
            context.out_path,
            job.result_filename,
            cancelled=self._stop.is_set,
        )
        accepted = reply.get("sha256")
        if isinstance(accepted, str) and accepted and accepted != job.result_sha256:
            raise ArcError("ARC принял пакет с другой контрольной суммой")
        job.say("Пакет принят ARC")
        self._check_active(job)
        client.complete(
            callback["complete_url"],
            callback["header"],
            callback["token"],
            {
                "status": "success",
                "message": f"Собрано: {job.result_filename} ({format_size(job.result_size)})",
                "run_url": self._config.job_url(job.id),
                "log_tail": job.log_tail,
            },
        )

    def _fail(self, job: Job, task: Task, client: ArcClient, message: str) -> None:
        job.status = FAILED
        job.message = message[:500]
        job.say(f"Ошибка: {message}")
        callback = task.payload["callback"]
        try:
            client.complete(
                callback["complete_url"],
                callback["header"],
                callback["token"],
                {
                    "status": "failed",
                    "message": job.message,
                    "run_url": self._config.job_url(job.id),
                    "log_tail": job.log_tail,
                },
            )
        except ArcError as exc:
            logger.error("Задание %s: ARC не принял отчёт об ошибке: %s", job.id, exc)
