"""Фоновый обработчик ARC.

Запускается отдельным процессом: ``python -m arc.worker``. В HTTP-обработчиках
тяжёлые операции не выполняются — они только ставят задачу в очередь.
"""

from __future__ import annotations

import contextlib
import logging
import signal
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from arc import __version__
from arc import audit as audit_service
from arc.audit import record as audit_record
from arc.backup import create_backup, delete_backup, list_backups, restore_payload, verify_backup
from arc.config import Settings, load_settings
from arc.constants import ArtifactKind, ArtifactState, AvStatus, BuildStatus, JobKind, JobStatus
from arc.db import build_engine, build_session_factory
from arc.integrations import ci as ci_integration
from arc.integrations import google_drive as gdrive
from arc.jobs import claim, complete, enqueue, fail
from arc.models import (
    Artifact,
    AuditLog,
    AuthSession,
    Backup,
    BuildJob,
    Job,
    RateLimitBucket,
    RegistrationCode,
    Setting,
    User,
    WorkerHeartbeat,
    utcnow,
)
from arc.scanner import scan_file
from arc.settings_store import SettingsStore
from arc.storage import Storage

logger = logging.getLogger("arc.worker")

WORKER_STATE_KEY = "worker.state"
STALE_JOB_MINUTES = 15
HEARTBEAT_SECONDS = 20
MAINTENANCE_SECONDS = 300


@dataclass
class WorkerContext:
    settings: Settings
    storage: Storage
    store: SettingsStore
    factory: sessionmaker[Session]
    name: str = "default"


# --- Обработчики задач ---


def handle_scan(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    artifact = db.get(Artifact, job.payload.get("artifact_id"))
    if artifact is None or artifact.state == ArtifactState.DELETED.value:
        return {"skipped": "artifact_missing"}
    if not ctx.storage.exists(artifact.storage_key):
        artifact.av_status = AvStatus.ERROR.value
        artifact.av_detail = "Файл не найден в хранилище"
        artifact.av_checked_at = utcnow()
        return {"status": artifact.av_status}
    result = scan_file(ctx.storage.path(artifact.storage_key), ctx.settings)
    artifact.av_status = result.status.value
    artifact.av_scanner = result.scanner
    artifact.av_detail = result.detail
    artifact.av_checked_at = utcnow()
    audit_record(
        db,
        action="artifact.scanned",
        entity_type="artifact",
        entity_id=artifact.id,
        details={"status": result.status.value, "scanner": result.scanner, "filename": artifact.filename},
    )
    if result.status == AvStatus.INFECTED:
        _notify_owners(
            db,
            "Обнаружена угроза в загруженном файле",
            f"Файл {artifact.filename} помечен антивирусом как опасный. Публикация заблокирована.",
            "/admin/artifacts/" + artifact.id,
        )
    if result.status == AvStatus.ERROR:
        raise RuntimeError(result.detail or "Ошибка сканирования")
    return {"status": result.status.value}


def handle_create_backup(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    backup = create_backup(
        db,
        storage=ctx.storage,
        settings=ctx.settings,
        store=ctx.store,
        kind=str(job.payload.get("kind") or "manual"),
        created_by=job.payload.get("created_by"),
    )
    audit_record(
        db,
        action="backup.created",
        entity_type="backup",
        entity_id=backup.id,
        details={"kind": backup.kind, "size": backup.size, "encrypted": backup.encrypted},
    )
    should_upload = bool(job.payload.get("upload", True))
    if (
        should_upload
        and backup.encrypted
        and ctx.store.get(db, "backups.upload_to_gdrive")
        and gdrive.is_connected(db, ctx.settings)
    ):
        enqueue(db, JobKind.UPLOAD_BACKUP.value, {"backup_id": backup.id})
    enqueue(db, JobKind.PRUNE_BACKUPS.value, {})
    return {"backup_id": backup.id, "size": backup.size}


def handle_upload_backup(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    backup = db.get(Backup, job.payload.get("backup_id"))
    if backup is None or backup.deleted_at is not None:
        return {"skipped": "backup_missing"}
    if not backup.encrypted:
        backup.error = "Копия не зашифрована: задайте BACKUP_ENCRYPTION_KEY для отправки в Google Drive"
        db.flush()
        return {"skipped": "not_encrypted"}
    if not gdrive.is_connected(db, ctx.settings):
        backup.error = "Google Drive не подключён"
        db.flush()
        return {"skipped": "not_connected"}
    if not ctx.storage.exists(backup.storage_key):
        raise RuntimeError("Файл резервной копии не найден")

    backup.status = "uploading"
    db.flush()
    try:
        token = gdrive.get_access_token(db, ctx.settings)
        _root, month = gdrive.ensure_backup_folder(token, backup.created_at)
        blob = ctx.storage.path(backup.storage_key).read_bytes()
        file_id = gdrive.upload_file(
            token, month, backup.storage_key.rsplit("/", 1)[-1], blob, "application/octet-stream"
        )
        manifest = dict(backup.manifest or {})
        manifest_name = manifest.get("manifest_file") or ""
        if manifest_name:
            manifest_id = gdrive.upload_file(
                token, month, manifest_name, _manifest_bytes(manifest), "application/json"
            )
            manifest["gdrive_manifest_file_id"] = manifest_id
    except gdrive.DriveError as exc:
        backup.status = "ready"
        backup.error = str(exc)[:500]
        db.flush()
        raise RuntimeError(str(exc)) from exc

    backup.gdrive_file_id = file_id
    backup.gdrive_folder_id = month
    backup.status = "uploaded"
    backup.uploaded_at = utcnow()
    backup.error = ""
    backup.manifest = manifest
    audit_record(
        db,
        action="backup.uploaded",
        entity_type="backup",
        entity_id=backup.id,
        details={"gdrive_file_id": file_id, "folder_id": month},
    )
    return {"gdrive_file_id": file_id}


def _manifest_bytes(manifest: dict[str, Any]) -> bytes:
    import json

    return json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")


def handle_restore_backup(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    backup = db.get(Backup, job.payload.get("backup_id"))
    if backup is None or backup.deleted_at is not None:
        raise RuntimeError("Резервная копия не найдена")
    result = verify_backup(db, backup, storage=ctx.storage, settings=ctx.settings)
    if not result.ok or result.payload is None:
        raise RuntimeError(result.message)

    actor = db.get(User, job.payload.get("actor_id")) if job.payload.get("actor_id") else None
    safety = create_backup(
        db,
        storage=ctx.storage,
        settings=ctx.settings,
        store=ctx.store,
        kind="pre_restore",
        created_by=actor.id if actor else None,
    )
    audit_record(
        db,
        action="backup.safety_created",
        entity_type="backup",
        entity_id=safety.id,
        actor=actor,
        details={"before_restore_of": backup.id},
    )
    report = restore_payload(db, result.payload, storage=ctx.storage, store=ctx.store, actor=actor)
    audit_record(
        db,
        action="backup.restored",
        entity_type="backup",
        entity_id=backup.id,
        actor=actor,
        details={
            "apps": report["apps"],
            "versions": report["versions"],
            "assignments": report["assignments"],
        },
    )
    return {"safety_backup_id": safety.id, **report}


def handle_trigger_build(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    build = db.get(BuildJob, job.payload.get("build_id"))
    if build is None:
        return {"skipped": "build_missing"}
    if build.status not in {BuildStatus.QUEUED.value, BuildStatus.FAILED.value}:
        return {"skipped": "already_started", "status": build.status}
    if not ctx.settings.ci_configured:
        build.status = BuildStatus.FAILED.value
        build.ci_message = "Сборка не подключена: не заданы CI_WEBHOOK_URL и секреты"
        build.finished_at = utcnow()
        db.flush()
        return {"skipped": "ci_not_configured"}
    ci_integration.trigger(db, ctx.settings, build)
    audit_record(
        db,
        action="build.triggered",
        entity_type="build",
        entity_id=build.id,
        details={"status": build.status, "provider": build.ci_provider},
    )
    if build.status == BuildStatus.FAILED.value:
        raise RuntimeError(build.ci_message or "CI недоступен")
    return {"status": build.status}


def handle_cleanup_source(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    artifact = db.get(Artifact, job.payload.get("artifact_id"))
    if artifact is None or artifact.kind != ArtifactKind.SOURCE.value:
        return {"skipped": "not_source"}
    if artifact.state == ArtifactState.DELETED.value:
        return {"skipped": "already_deleted"}
    ctx.storage.remove(artifact.storage_key)
    artifact.state = ArtifactState.DELETED.value
    artifact.deleted_reason = "Сборка завершена: рабочая копия исходников удалена"
    artifact.updated_at = utcnow()
    ctx.storage.invalidate_usage()
    audit_record(
        db,
        action="source.deleted",
        entity_type="artifact",
        entity_id=artifact.id,
        details={"filename": artifact.filename, "size": artifact.size},
    )
    return {"deleted": artifact.id}


def handle_prune_backups(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    retention = int(ctx.store.get(db, "backups.retention_count"))
    backups = list_backups(db)
    removed: list[str] = []
    token: str | None = None
    for old in backups[retention:]:
        if old.gdrive_file_id and gdrive.is_connected(db, ctx.settings):
            try:
                token = token or gdrive.get_access_token(db, ctx.settings)
                gdrive.delete_file(token, old.gdrive_file_id)
                manifest_id = (old.manifest or {}).get("gdrive_manifest_file_id")
                if manifest_id:
                    gdrive.delete_file(token, manifest_id)
            except Exception as exc:  # noqa: BLE001 — локальная копия удаляется в любом случае
                logger.warning("Не удалось удалить копию из Google Drive: %s", exc)
        delete_backup(db, old, ctx.storage)
        audit_record(
            db,
            action="backup.pruned",
            entity_type="backup",
            entity_id=old.id,
            details={"retention": retention, "created_at": old.created_at.isoformat()},
        )
        removed.append(old.id)
    return {"removed": removed}


def handle_prune_ip(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    days = int(ctx.store.get(db, "privacy.ip_retention_days"))
    cutoff = utcnow() - timedelta(days=days)
    # Обезличивание IP — единственное разрешённое изменение записей журнала.
    with audit_service.maintenance(db):
        audit_result = db.execute(
            update(AuditLog).where(AuditLog.created_at < cutoff, AuditLog.ip.is_not(None)).values(ip=None)
        )
    sessions_result = db.execute(
        update(AuthSession)
        .where(AuthSession.last_seen_at < cutoff, AuthSession.ip.is_not(None))
        .values(ip=None)
    )
    db.flush()
    return {"audit_rows": audit_result.rowcount or 0, "sessions": sessions_result.rowcount or 0}


def stale_builds(db: Session, now, hours: int) -> list[BuildJob]:  # type: ignore[no-untyped-def]
    """Сборки, которые сборщик так и не завершил: переводит в «неудачно» и снимает токены.

    Без этого сборка, о которой сборщик не сообщил (он выключен, потерял сеть
    или был переустановлен), висела бы в статусе «собирается» бесконечно.
    """
    cutoff = now - timedelta(hours=hours)
    builds = list(
        db.execute(
            select(BuildJob).where(
                BuildJob.status == BuildStatus.BUILDING.value,
                BuildJob.started_at.is_not(None),
                BuildJob.started_at < cutoff,
            )
        ).scalars()
    )
    for build in builds:
        build.status = BuildStatus.FAILED.value
        build.finished_at = now
        build.ci_message = f"Сборщик не ответил в течение {hours} ч"
        build.callback_token_hash = None
        build.source_token_hash = None
        build.source_token_expires_at = None
        if build.source_artifact_id:
            enqueue(db, JobKind.CLEANUP_SOURCE.value, {"artifact_id": build.source_artifact_id})
    return builds


def cleanup_expired(db: Session, now) -> dict[str, int]:  # type: ignore[no-untyped-def]
    """Удаляет записи, которые больше не нужны: сессии, коды регистрации, корзины rate limit.

    Без очистки таблицы растут бесконечно: у каждого IP и каждого маршрута свой ключ.
    Записи удаляются с запасом в сутки, чтобы не терять недавнюю историю.
    """
    cutoff = now - timedelta(days=1)
    sessions = db.execute(delete(AuthSession).where(AuthSession.expires_at < cutoff)).rowcount or 0
    codes = db.execute(delete(RegistrationCode).where(RegistrationCode.expires_at < cutoff)).rowcount or 0
    buckets = (
        db.execute(
            delete(RateLimitBucket).where(
                RateLimitBucket.window_start < cutoff,
                or_(RateLimitBucket.blocked_until.is_(None), RateLimitBucket.blocked_until < now),
            )
        ).rowcount
        or 0
    )
    return {"sessions": sessions, "registration_codes": codes, "rate_limit_buckets": buckets}


HANDLERS = {
    JobKind.SCAN_ARTIFACT.value: handle_scan,
    JobKind.CREATE_BACKUP.value: handle_create_backup,
    JobKind.UPLOAD_BACKUP.value: handle_upload_backup,
    JobKind.RESTORE_BACKUP.value: handle_restore_backup,
    JobKind.TRIGGER_BUILD.value: handle_trigger_build,
    JobKind.CLEANUP_SOURCE.value: handle_cleanup_source,
    JobKind.PRUNE_BACKUPS.value: handle_prune_backups,
    JobKind.PRUNE_IP.value: handle_prune_ip,
}


def run_job(ctx: WorkerContext, db: Session, job: Job) -> dict[str, Any]:
    handler = HANDLERS.get(job.kind)
    if handler is None:
        raise RuntimeError(f"Неизвестный тип задачи: {job.kind}")
    return handler(ctx, db, job)


def _notify_owners(db: Session, title: str, body: str, link: str) -> None:
    from arc.constants import Role
    from arc.models import Notification

    for owner in db.execute(
        select(User).where(User.role == Role.OWNER.value, User.is_active.is_(True))
    ).scalars():
        db.add(
            Notification(
                user_id=owner.id, kind="warning", title=title[:160], body=body[:600], link=link[:300]
            )
        )
    db.flush()


class Worker:
    def __init__(self, settings: Settings | None = None, name: str = "default") -> None:
        self.settings = settings or load_settings()
        self.engine = build_engine(self.settings)
        self.factory = build_session_factory(self.engine)
        self.storage = Storage(self.settings.storage_dir, self.settings.storage_quota_mb * 1024 * 1024)
        self.store = SettingsStore(self.settings)
        self.name = name
        self._stop = False

    def ctx(self) -> WorkerContext:
        return WorkerContext(self.settings, self.storage, self.store, self.factory, self.name)

    def run_once(self) -> bool:
        """Обрабатывает одну задачу. Возвращает True, если задача была."""
        ctx = self.ctx()
        with self.factory() as db:
            job = claim(db, self.name)
            if job is None:
                db.rollback()
                return False
            db.commit()
            job_id, kind = job.id, job.kind

        with self.factory() as db:
            job = db.get(Job, job_id)
            if job is None:
                return True
            try:
                result = run_job(ctx, db, job)
                complete(db, job, result)
                db.commit()
                logger.info("Задача %s (%s) выполнена", kind, job_id[:8])
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                job = db.get(Job, job_id)
                if job is not None:
                    fail(db, job, f"{type(exc).__name__}: {exc}")
                    db.commit()
                logger.error(
                    "Задача %s (%s) завершилась ошибкой: %s\n%s",
                    kind,
                    job_id[:8],
                    exc,
                    traceback.format_exc(),
                )
        return True

    def heartbeat(self) -> None:
        with self.factory() as db:
            beat = db.get(WorkerHeartbeat, self.name)
            if beat is None:
                beat = WorkerHeartbeat(name=self.name, version=__version__)
                db.add(beat)
            beat.last_seen_at = utcnow()
            beat.version = __version__
            db.commit()

    def maintenance(self) -> None:
        """Периодические задачи: расписание копий, очистка IP, зависшие задачи."""
        now = utcnow()
        with self.factory() as db:
            stale_before = now - timedelta(minutes=STALE_JOB_MINUTES)
            db.execute(
                update(Job)
                .where(Job.status == JobStatus.RUNNING.value, Job.locked_at < stale_before)
                .values(status=JobStatus.QUEUED.value, locked_at=None, locked_by=None)
            )
            row = db.get(Setting, WORKER_STATE_KEY)
            state = dict(row.value) if row else {}
            changed = False

            schedule = self.store.get(db, "backups.schedule")
            last_backup = _parse_iso(state.get("last_backup"))
            interval = timedelta(days=7) if schedule == "weekly" else timedelta(days=1)
            if schedule in {"daily", "weekly"} and (last_backup is None or now - last_backup >= interval):
                pending = db.execute(
                    select(Job.id).where(
                        Job.kind == JobKind.CREATE_BACKUP.value,
                        Job.status.in_([JobStatus.QUEUED.value, JobStatus.RUNNING.value]),
                    )
                ).first()
                if pending is None:
                    enqueue(db, JobKind.CREATE_BACKUP.value, {"kind": "scheduled", "upload": True})
                    state["last_backup"] = now.isoformat()
                    changed = True

            last_prune = _parse_iso(state.get("last_prune_ip"))
            if last_prune is None or now - last_prune >= timedelta(days=1):
                enqueue(db, JobKind.PRUNE_IP.value, {})
                state["last_prune_ip"] = now.isoformat()
                changed = True

            last_cleanup = _parse_iso(state.get("last_cleanup"))
            if last_cleanup is None or now - last_cleanup >= timedelta(hours=1):
                removed = cleanup_expired(db, now)
                state["last_cleanup"] = now.isoformat()
                changed = True
                if any(removed.values()):
                    logger.info("Очистка устаревших записей: %s", removed)

            for build in stale_builds(db, now, self.settings.ci_build_timeout_hours):
                audit_record(
                    db,
                    action="build.timed_out",
                    entity_type="build",
                    entity_id=build.id,
                    details={"hours": self.settings.ci_build_timeout_hours},
                )
                logger.warning("Сборка %s не получила ответа от сборщика и помечена неудачной", build.id)

            if changed:
                if row is None:
                    db.add(Setting(key=WORKER_STATE_KEY, value=state))
                else:
                    row.value = state
            db.commit()

    def _heartbeat_loop(self) -> None:
        """Отмечает работоспособность в отдельном потоке — и во время долгих задач."""
        while not self._stop:
            try:
                self.heartbeat()
            except Exception as exc:  # noqa: BLE001
                logger.error("Ошибка heartbeat: %s", exc)
            deadline = time.monotonic() + HEARTBEAT_SECONDS
            while not self._stop and time.monotonic() < deadline:
                time.sleep(min(0.5, max(0.01, deadline - time.monotonic())))

    def run_forever(self) -> None:
        self._install_signals()
        logger.info("ARC worker запущен (версия %s)", __version__)
        # Панель считает worker живым, если отметка свежее WORKER_STALE_SECONDS,
        # поэтому heartbeat идёт постоянно, а не только между задачами.
        beat = threading.Thread(target=self._heartbeat_loop, name="arc-heartbeat", daemon=True)
        beat.start()
        last_maintenance = time.monotonic()
        while not self._stop:
            try:
                worked = self.run_once()
            except Exception as exc:  # noqa: BLE001
                logger.error("Ошибка worker-а: %s", exc)
                worked = False
            if time.monotonic() - last_maintenance >= MAINTENANCE_SECONDS:
                try:
                    self.maintenance()
                except Exception as exc:  # noqa: BLE001
                    logger.error("Ошибка обслуживания: %s", exc)
                last_maintenance = time.monotonic()
            if not worked:
                time.sleep(max(0.5, self.settings.worker_poll_seconds))
        beat.join(timeout=2.0)
        logger.info("ARC worker остановлен")

    def _install_signals(self) -> None:
        def handler(_signum, _frame):  # type: ignore[no-untyped-def]
            self._stop = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(ValueError):  # pragma: no cover - не основной поток
                signal.signal(sig, handler)


def _parse_iso(value: Any):  # type: ignore[no-untyped-def]
    if not value:
        return None
    try:
        from datetime import datetime

        parsed = datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=utcnow().tzinfo)
    except ValueError:
        return None


def main() -> int:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    Worker(settings).run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
