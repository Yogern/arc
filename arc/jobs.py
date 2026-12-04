"""Очередь фоновых задач в БД. Выполняет только отдельный worker-процесс."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from arc.constants import JobStatus
from arc.models import Job, User, WorkerHeartbeat, utcnow

WORKER_STALE_SECONDS = 90


def enqueue(
    db: Session,
    kind: str,
    payload: dict[str, Any],
    *,
    created_by: User | None = None,
    run_after=None,  # type: ignore[no-untyped-def]
    max_attempts: int = 3,
) -> Job:
    job = Job(
        kind=kind,
        payload=payload,
        status=JobStatus.QUEUED.value,
        max_attempts=max_attempts,
        run_after=run_after or utcnow(),
        created_by=created_by.id if created_by else None,
    )
    db.add(job)
    db.flush()
    return job


def claim(db: Session, worker_name: str) -> Job | None:
    """Забирает следующую задачу. Блокировка строки защищает от двойного выполнения."""
    now = utcnow()
    job = db.execute(
        select(Job)
        .where(Job.status == JobStatus.QUEUED.value, Job.run_after <= now)
        .order_by(Job.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).scalar_one_or_none()
    if job is None:
        return None
    job.status = JobStatus.RUNNING.value
    job.locked_at = now
    job.locked_by = worker_name
    job.attempts += 1
    db.flush()
    return job


def complete(db: Session, job: Job, result: dict[str, Any] | None = None) -> None:
    job.status = JobStatus.DONE.value
    job.result = result or {}
    job.last_error = ""
    job.finished_at = utcnow()
    db.flush()


def fail(db: Session, job: Job, error: str, *, retry: bool = True) -> None:
    """Отмечает задачу неуспешной; при необходимости возвращает в очередь с задержкой."""
    job.last_error = error[:500]
    if retry and job.attempts < job.max_attempts:
        job.status = JobStatus.QUEUED.value
        job.run_after = utcnow() + timedelta(seconds=min(300, 30 * job.attempts))
    else:
        job.status = JobStatus.FAILED.value
        job.finished_at = utcnow()
    db.flush()


def queue_stats(db: Session) -> dict[str, int]:
    rows = db.execute(select(Job.status, func.count()).group_by(Job.status)).all()
    stats = {status.value: 0 for status in JobStatus}
    for status, count in rows:
        stats[status] = int(count)
    return stats


def worker_alive(db: Session, name: str = "default") -> bool:
    beat = db.get(WorkerHeartbeat, name)
    if beat is None:
        return False
    return (utcnow() - beat.last_seen_at).total_seconds() <= WORKER_STALE_SECONDS


def last_worker_seen(db: Session, name: str = "default"):  # type: ignore[no-untyped-def]
    beat = db.get(WorkerHeartbeat, name)
    return beat.last_seen_at if beat else None
