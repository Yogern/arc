"""Командный интерфейс ARC: первый владелец, проверка и очистка аудита, проверка конфигурации.

Примеры:
    python -m arc.cli create-owner --email owner@example.org
    python -m arc.cli verify-audit
    python -m arc.cli prune-audit --days 365 --yes
    python -m arc.cli check-config
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from arc import audit as audit_service
from arc.config import SettingsError, load_settings
from arc.constants import Role
from arc.db import build_engine, build_session_factory
from arc.models import AuditLog, Setting, User, utcnow
from arc.security import hash_password, validate_password_strength


def _read_password(email: str) -> str:
    env_password = os.environ.get("ARC_OWNER_PASSWORD")
    if env_password:
        return env_password
    if not sys.stdin.isatty():
        raise SystemExit(
            "Пароль не передан: задайте ARC_OWNER_PASSWORD или запустите команду в интерактивном терминале."
        )
    first = getpass.getpass("Пароль владельца: ")
    second = getpass.getpass("Повторите пароль: ")
    if first != second:
        raise SystemExit("Пароли не совпадают.")
    return first


def cmd_create_owner(args: argparse.Namespace) -> int:
    settings = load_settings()
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    email = (args.email or "").strip().lower()
    if "@" not in email or len(email) > 254:
        print("Укажите корректный адрес электронной почты.", file=sys.stderr)
        return 2
    with factory() as db:
        existing_owner = db.execute(select(User.id).where(User.role == Role.OWNER.value).limit(1)).first()
        if existing_owner:
            print("Владелец уже создан. Используйте приглашения в админ-панели.", file=sys.stderr)
            return 1
        if db.execute(select(User.id).where(User.email == email).limit(1)).first():
            print("Пользователь с таким адресом уже существует.", file=sys.stderr)
            return 1
        password = _read_password(email)
        errors = validate_password_strength(password, email)
        if errors:
            print("Пароль не подходит: " + " ".join(errors), file=sys.stderr)
            return 2
        user = User(
            email=email,
            display_name=(args.display_name or "").strip()[:120],
            password_hash=hash_password(password),
            role=Role.OWNER.value,
            is_active=True,
        )
        db.add(user)
        db.flush()
        audit_service.record(
            db,
            action="user.owner_created",
            actor=user,
            entity_type="user",
            entity_id=user.id,
            details={"method": "cli"},
        )
        db.commit()
    print(f"Владелец {email} создан. Войдите на {settings.app_base_url}/login и настройте MFA.")
    return 0


def cmd_verify_audit(_args: argparse.Namespace) -> int:
    settings = load_settings()
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    with factory() as db:
        ok, checked, message = audit_service.verify_chain(db)
    print(f"{message}. Проверено записей: {checked}.")
    return 0 if ok else 1


def cmd_prune_audit(args: argparse.Namespace) -> int:
    if not args.yes:
        print("Удаление старых записей аудита требует флага --yes.", file=sys.stderr)
        return 2
    if args.days < 30:
        print("Минимальный срок хранения — 30 дней.", file=sys.stderr)
        return 2
    settings = load_settings()
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    cutoff = utcnow() - timedelta(days=args.days)
    with factory() as db:
        old = list(
            db.execute(
                select(AuditLog).where(AuditLog.created_at < cutoff).order_by(AuditLog.seq.asc())
            ).scalars()
        )
        if not old:
            print("Нет записей старше указанного срока.")
            return 0
        remaining = db.execute(
            select(AuditLog.seq).where(AuditLog.created_at >= cutoff).order_by(AuditLog.seq.asc()).limit(1)
        ).scalar()
        last = old[-1]
        if remaining is not None and remaining != last.seq + 1:
            print("Удаление нарушило бы цепочку: найдены записи с неожиданным порядком.", file=sys.stderr)
            return 1
        anchor = db.get(Setting, audit_service.ANCHOR_KEY)
        if anchor is None:
            anchor = Setting(key=audit_service.ANCHOR_KEY, value={})
            db.add(anchor)
        anchor.value = {"seq": last.seq, "hash": last.entry_hash}
        with audit_service.maintenance(db):
            for entry in old:
                db.delete(entry)
        db.flush()
        audit_service.record(
            db,
            action="audit.pruned",
            entity_type="audit",
            details={"removed": len(old), "before": cutoff.isoformat(), "anchor_seq": last.seq},
        )
        db.commit()
        ok, checked, message = audit_service.verify_chain(db)
    print(f"Удалено записей: {len(old)}. {message}. Проверено записей: {checked}.")
    return 0 if ok else 1


def cmd_check_config(_args: argparse.Namespace) -> int:
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 1
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    try:
        with factory() as db:
            users = int(db.execute(select(func.count()).select_from(User)).scalar_one())
            owners = int(
                db.execute(
                    select(func.count()).select_from(User).where(User.role == Role.OWNER.value)
                ).scalar_one()
            )
    except SQLAlchemyError as exc:
        print(
            "Не удалось прочитать базу данных: схема не создана или БД недоступна. "
            "Выполните `alembic upgrade head`.",
            file=sys.stderr,
        )
        print(f"  Подробности: {str(exc).splitlines()[0]}", file=sys.stderr)
        return 1
    print("Конфигурация корректна.")
    print(f"  Окружение:        {settings.arc_env}")
    print(f"  Базовый URL:      {settings.app_base_url}")
    print(f"  База данных:      {'SQLite' if settings.is_sqlite else 'PostgreSQL'}")
    print(f"  Хранилище:        {settings.storage_dir}")
    print(f"  Квота хранилища:  {settings.storage_quota_mb} МБ")
    print(
        "  Лимит загрузки:   "
        + ("без предела" if settings.max_upload_mb == 0 else f"{settings.max_upload_mb} МБ")
    )
    print(f"  Антивирус:        {'подключён' if settings.av_configured else 'не подключён'}")
    print(f"  Сборка CI:        {'подключена' if settings.ci_configured else 'не подключена'}")
    print(f"  Google Drive:     {'настроен' if settings.google_configured else 'не настроен'}")
    print(f"  Почта SMTP:       {'настроена' if settings.smtp_configured else 'не настроена'}")
    print(f"  Шифрование копий: {'да' if settings.backup_key_bytes else 'нет'}")
    print(f"  Пользователей:    {users} (владельцев: {owners})")
    return 0


def cmd_console(_args: argparse.Namespace) -> int:
    from arc.console import Console

    Console().run()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arc", description="Служебные команды ARC")
    sub = parser.add_subparsers(dest="command", required=True)

    owner = sub.add_parser("create-owner", help="Создать первого владельца каталога")
    owner.add_argument("--email", required=True, help="Адрес электронной почты владельца")
    owner.add_argument("--display-name", default="", help="Отображаемое имя")
    owner.set_defaults(func=cmd_create_owner)

    verify = sub.add_parser("verify-audit", help="Проверить цепочку хешей журнала аудита")
    verify.set_defaults(func=cmd_verify_audit)

    prune = sub.add_parser("prune-audit", help="Удалить записи аудита старше указанного срока")
    prune.add_argument("--days", type=int, default=365, help="Срок хранения в днях (не менее 30)")
    prune.add_argument("--yes", action="store_true", help="Подтвердить удаление")
    prune.set_defaults(func=cmd_prune_audit)

    check = sub.add_parser("check-config", help="Проверить конфигурацию и показать состояние интеграций")
    check.set_defaults(func=cmd_check_config)

    console = sub.add_parser("console", help="Интерактивная консоль управления (help — список команд)")
    console.set_defaults(func=cmd_console)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except SettingsError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
