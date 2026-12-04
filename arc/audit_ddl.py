"""DDL защиты журнала аудита: триггеры «только добавление».

Журнал ``audit_logs`` дополняется записями; изменять их нельзя. Два исключения:

* обезличивание IP-адреса (``ip`` → ``NULL``) по сроку хранения;
* удаление старых записей при очистке по сроку хранения — только пока в
  таблице ``audit_maintenance`` есть строка (см. ``arc.audit.maintenance``).
  Строка вставляется и удаляется в одной транзакции, поэтому другие
  подключения её не видят и удалять записи не могут.

Триггеры создаются и при ``Base.metadata.create_all`` (разработка, тесты), и
миграцией Alembic — из этого же набора выражений.
"""

from __future__ import annotations

_UPDATED_COLUMNS = (
    "seq",
    "prev_hash",
    "entry_hash",
    "action",
    "entity_type",
    "entity_id",
    "details",
    "created_at",
    "actor_user_id",
    "actor_email",
    "user_agent",
)


def _sqlite_same(column: str) -> str:
    return f"NEW.{column} IS OLD.{column}"


def _postgres_same(column: str) -> str:
    if column == "details":
        return "NEW.details::jsonb IS NOT DISTINCT FROM OLD.details::jsonb"
    return f"NEW.{column} IS NOT DISTINCT FROM OLD.{column}"


UPDATE_MESSAGE = "audit_logs: допустимо только обезличивание IP-адреса"
DELETE_MESSAGE = "audit_logs: удаление допустимо только при очистке по сроку хранения"

SQLITE_STATEMENTS = (
    f"""
CREATE TRIGGER audit_logs_no_update BEFORE UPDATE ON audit_logs
WHEN NOT (
    OLD.ip IS NOT NULL AND NEW.ip IS NULL
    AND {" AND ".join(_sqlite_same(column) for column in _UPDATED_COLUMNS)}
)
BEGIN
    SELECT RAISE(ABORT, '{UPDATE_MESSAGE}');
END
""".strip(),
    f"""
CREATE TRIGGER audit_logs_no_delete BEFORE DELETE ON audit_logs
WHEN NOT EXISTS (SELECT 1 FROM audit_maintenance WHERE id = 1)
BEGIN
    SELECT RAISE(ABORT, '{DELETE_MESSAGE}');
END
""".strip(),
)

POSTGRESQL_STATEMENTS = (
    f"""
CREATE OR REPLACE FUNCTION arc_audit_logs_no_update() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF OLD.ip IS NOT NULL AND NEW.ip IS NULL
       AND {" AND ".join(_postgres_same(column) for column in _UPDATED_COLUMNS)}
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '{UPDATE_MESSAGE}';
END
$fn$
""".strip(),
    """
CREATE TRIGGER audit_logs_no_update BEFORE UPDATE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION arc_audit_logs_no_update()
""".strip(),
    f"""
CREATE OR REPLACE FUNCTION arc_audit_logs_no_delete() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF EXISTS (SELECT 1 FROM audit_maintenance WHERE id = 1) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '{DELETE_MESSAGE}';
END
$fn$
""".strip(),
    """
CREATE TRIGGER audit_logs_no_delete BEFORE DELETE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION arc_audit_logs_no_delete()
""".strip(),
)

POSTGRESQL_DROP_STATEMENTS = (
    "DROP TRIGGER IF EXISTS audit_logs_no_update ON audit_logs",
    "DROP TRIGGER IF EXISTS audit_logs_no_delete ON audit_logs",
    "DROP FUNCTION IF EXISTS arc_audit_logs_no_update()",
    "DROP FUNCTION IF EXISTS arc_audit_logs_no_delete()",
)

STATEMENTS: dict[str, tuple[str, ...]] = {
    "sqlite": SQLITE_STATEMENTS,
    "postgresql": POSTGRESQL_STATEMENTS,
}


def create_statements(dialect: str) -> tuple[str, ...]:
    """Выражения, создающие триггеры для указанного диалекта."""
    return STATEMENTS.get(dialect, ())


def drop_statements(dialect: str) -> tuple[str, ...]:
    """Выражения, удаляющие триггеры (для PostgreSQL — вместе с функциями)."""
    if dialect == "postgresql":
        return POSTGRESQL_DROP_STATEMENTS
    return ()
