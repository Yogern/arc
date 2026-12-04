"""Аудит: только добавление, цепочка хешей, проверка целостности."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from arc.models import AuditLog, User, utcnow

GENESIS = "0" * 64


def record(
    db: Session,
    *,
    action: str,
    actor: User | None = None,
    entity_type: str = "",
    entity_id: str = "",
    details: dict[str, Any] | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    actor_email: str | None = None,
) -> AuditLog:
    """Добавляет запись аудита. Секреты, пароли и содержимое файлов сюда не передаются."""
    last_hash = db.execute(select(AuditLog.entry_hash).order_by(AuditLog.seq.desc()).limit(1)).scalar()
    prev = last_hash or GENESIS
    created_at = utcnow()
    details = _sanitize(details or {})
    entry = AuditLog(
        actor_user_id=actor.id if actor else None,
        actor_email=(actor.email if actor else actor_email),
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id)[:64],
        details=details,
        ip=ip,
        user_agent=(user_agent or "")[:200] or None,
        created_at=created_at,
        prev_hash=prev,
        entry_hash=AuditLog.compute_hash(
            prev,
            created_at,
            actor.id if actor else None,
            action,
            entity_type,
            str(entity_id)[:64],
            details,
        ),
    )
    db.add(entry)
    db.flush()
    return entry


_FORBIDDEN_KEYS = {
    "password",
    "password_hash",
    "token",
    "secret",
    "refresh_token",
    "access_token",
    "mfa_secret",
    "code",
    "content",
    "source",
}


def _sanitize(details: dict[str, Any]) -> dict[str, Any]:
    """Удаляет ключи, похожие на секреты, и обрезает длинные значения."""
    clean: dict[str, Any] = {}
    for key, value in details.items():
        lowered = key.lower()
        if lowered in _FORBIDDEN_KEYS or lowered.endswith("_token") or lowered.endswith("_secret"):
            clean[key] = "[скрыто]"
            continue
        if isinstance(value, str) and len(value) > 500:
            value = value[:500] + "…"
        clean[key] = value
    return clean


ANCHOR_KEY = "audit.anchor"


def get_anchor(db: Session) -> tuple[int, str]:
    """Начало цепочки: (seq последней удалённой записи, её хеш)."""
    from arc.models import Setting

    row = db.get(Setting, ANCHOR_KEY)
    if row is None:
        return 0, GENESIS
    return int(row.value.get("seq", 0)), str(row.value.get("hash", GENESIS))


def verify_chain(db: Session) -> tuple[bool, int, str]:
    """Проверяет цепочку хешей. Возвращает (ok, проверено записей, сообщение)."""
    anchor_seq, prev = get_anchor(db)
    checked = 0
    # Только нужные столбцы и пачки по 1000 строк: журнал может быть большим,
    # а проверка выполняется по явному запросу администратора.
    stmt = (
        select(
            AuditLog.seq,
            AuditLog.created_at,
            AuditLog.actor_user_id,
            AuditLog.action,
            AuditLog.entity_type,
            AuditLog.entity_id,
            AuditLog.details,
            AuditLog.prev_hash,
            AuditLog.entry_hash,
        )
        .order_by(AuditLog.seq.asc())
        .execution_options(yield_per=1000)
    )
    for row in db.execute(stmt):
        (
            seq,
            created_at,
            actor_user_id,
            action,
            entity_type,
            entity_id,
            details,
            prev_hash,
            entry_hash,
        ) = row
        if checked == 0 and seq != anchor_seq + 1:
            return (
                False,
                0,
                f"Нарушена последовательность: первая запись №{seq}, ожидалась №{anchor_seq + 1}",
            )
        expected = AuditLog.compute_hash(
            prev,
            created_at,
            actor_user_id,
            action,
            entity_type,
            entity_id,
            details,
        )
        if prev_hash != prev or entry_hash != expected:
            return False, checked, f"Нарушена целостность записи №{seq}"
        prev = entry_hash
        checked += 1
    return True, checked, "Цепочка аудита не нарушена"


@contextmanager
def maintenance(db: Session) -> Iterator[None]:
    """На время блока разрешает удаление записей аудита (очистка по сроку хранения).

    Флаг хранится в таблице ``audit_maintenance`` и виден только текущей транзакции:
    другие подключения по-прежнему не могут удалять записи журнала.
    """
    db.execute(text("INSERT INTO audit_maintenance (id) VALUES (1) ON CONFLICT (id) DO NOTHING"))
    try:
        yield
        db.flush()  # отложенные DELETE выполняются, пока флаг ещё на месте
    finally:
        db.execute(text("DELETE FROM audit_maintenance WHERE id = 1"))


def count(db: Session) -> int:
    return int(db.execute(select(func.count()).select_from(AuditLog)).scalar_one())
