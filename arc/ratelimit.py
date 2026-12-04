"""Ограничение частоты запросов (в БД, чтобы работать в нескольких процессах)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from arc.models import RateLimitBucket, utcnow


@dataclass(frozen=True)
class LimitResult:
    allowed: bool
    retry_after: int = 0
    remaining: int = 0


def hit(db: Session, key: str, limit: int, window_seconds: int, block_seconds: int = 0) -> LimitResult:
    """Регистрирует попытку и возвращает, разрешена ли она.

    ``limit`` — сколько попыток допустимо в окне ``window_seconds``. После
    превышения ключ блокируется на ``block_seconds`` (если задано).
    """
    now = utcnow()
    bucket = db.execute(
        select(RateLimitBucket).where(RateLimitBucket.key == key).with_for_update()
    ).scalar_one_or_none()

    if bucket is None:
        bucket = RateLimitBucket(key=key, count=0, window_start=now)
        db.add(bucket)
        try:
            db.flush()
        except Exception:  # noqa: BLE001 — гонка вставки: перечитываем строку
            db.rollback()
            bucket = db.execute(
                select(RateLimitBucket).where(RateLimitBucket.key == key).with_for_update()
            ).scalar_one()

    if bucket.blocked_until and bucket.blocked_until > now:
        return LimitResult(False, retry_after=int((bucket.blocked_until - now).total_seconds()) + 1)

    if (now - bucket.window_start).total_seconds() >= window_seconds:
        bucket.window_start = now
        bucket.count = 0
        bucket.blocked_until = None

    bucket.count += 1
    if bucket.count > limit:
        if block_seconds:
            bucket.blocked_until = now + timedelta(seconds=block_seconds)
            db.flush()
            return LimitResult(False, retry_after=block_seconds)
        db.flush()
        return LimitResult(
            False, retry_after=max(1, window_seconds - int((now - bucket.window_start).total_seconds()))
        )

    db.flush()
    return LimitResult(True, remaining=max(0, limit - bucket.count))


def reset(db: Session, key: str) -> None:
    bucket = db.execute(select(RateLimitBucket).where(RateLimitBucket.key == key)).scalar_one_or_none()
    if bucket is not None:
        db.delete(bucket)
        db.flush()


def peek(db: Session, key: str) -> RateLimitBucket | None:
    return db.execute(select(RateLimitBucket).where(RateLimitBucket.key == key)).scalar_one_or_none()
