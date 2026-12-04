"""Назначение приложений пользователям и группам.

Назначение только показывает приложение в каталоге пользователя и отправляет
уведомление. Оно никогда не запускает загрузку или установку на устройстве.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from arc.audit import record as audit_record
from arc.constants import AppStatus, VersionStatus
from arc.models import App, Assignment, Group, GroupMember, User, Version, utcnow
from arc.notifications import notify


class AssignmentError(ValueError):
    pass


@dataclass
class AssignedApp:
    assignment: Assignment
    app: App
    version: Version | None


def assign(
    db: Session,
    *,
    app: App,
    actor: User,
    user: User | None = None,
    group: Group | None = None,
    version: Version | None = None,
    note: str = "",
    ip: str | None = None,
) -> Assignment:
    if (user is None) == (group is None):
        raise AssignmentError("Укажите ровно одну цель: пользователя или группу")
    if version is not None and version.app_id != app.id:
        raise AssignmentError("Версия относится к другому приложению")

    duplicate = db.execute(
        select(Assignment.id).where(
            Assignment.app_id == app.id,
            Assignment.revoked_at.is_(None),
            Assignment.user_id == (user.id if user else None),
            Assignment.group_id == (group.id if group else None),
        )
    ).first()
    if duplicate:
        raise AssignmentError("Это приложение уже назначено выбранной цели")

    assignment = Assignment(
        app_id=app.id,
        version_id=version.id if version else None,
        user_id=user.id if user else None,
        group_id=group.id if group else None,
        note=(note or "").strip()[:300],
        created_by=actor.id,
    )
    db.add(assignment)
    db.flush()

    for user_id in target_user_ids(db, assignment):
        notify(
            db,
            user_id=user_id,
            kind="assignment",
            title=f"Вам доступно приложение «{app.name}»",
            body=(
                "Приложение добавлено в ваш каталог. Скачивание и установка выполняются только "
                "по вашему решению — ничего не устанавливается автоматически."
            ),
            link=f"/apps/{app.slug}",
        )
    audit_record(
        db,
        action="assignment.created",
        actor=actor,
        entity_type="assignment",
        entity_id=assignment.id,
        details={
            "app_id": app.id,
            "app_slug": app.slug,
            "user_id": user.id if user else None,
            "group_id": group.id if group else None,
            "version_id": version.id if version else None,
            "installs_automatically": False,
        },
        ip=ip,
    )
    return assignment


def target_user_ids(db: Session, assignment: Assignment) -> list[str]:
    if assignment.user_id:
        return [assignment.user_id]
    if not assignment.group_id:
        return []
    return [
        row[0]
        for row in db.execute(select(GroupMember.user_id).where(GroupMember.group_id == assignment.group_id))
    ]


def active_for_user(db: Session, user_id: str) -> list[Assignment]:
    group_ids = [
        row[0] for row in db.execute(select(GroupMember.group_id).where(GroupMember.user_id == user_id))
    ]
    conditions = [Assignment.user_id == user_id]
    if group_ids:
        conditions.append(Assignment.group_id.in_(group_ids))
    stmt = (
        select(Assignment)
        .where(Assignment.revoked_at.is_(None), or_(*conditions))
        .order_by(Assignment.created_at.desc())
    )
    return list(db.execute(stmt).scalars())


def visible_for_user(db: Session, user_id: str) -> list[AssignedApp]:
    """Назначенные приложения, которые пользователь действительно может увидеть (опубликованные)."""
    result: list[AssignedApp] = []
    for assignment in active_for_user(db, user_id):
        app = db.get(App, assignment.app_id)
        if app is None or app.status != AppStatus.PUBLISHED.value:
            continue
        version = None
        if assignment.version_id:
            pinned = db.get(Version, assignment.version_id)
            if pinned is not None and pinned.status == VersionStatus.PUBLISHED.value:
                version = pinned
        if version is None:
            version = db.execute(
                select(Version)
                .where(Version.app_id == app.id, Version.status == VersionStatus.PUBLISHED.value)
                .order_by(Version.published_at.desc(), Version.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()
        result.append(AssignedApp(assignment=assignment, app=app, version=version))
    return result


def revoke(db: Session, assignment: Assignment, actor: User, ip: str | None = None) -> None:
    assignment.revoked_at = utcnow()
    assignment.revoked_by = actor.id
    db.flush()
    audit_record(
        db,
        action="assignment.revoked",
        actor=actor,
        entity_type="assignment",
        entity_id=assignment.id,
        details={"app_id": assignment.app_id, "user_id": assignment.user_id, "group_id": assignment.group_id},
        ip=ip,
    )


def list_all(db: Session) -> list[Assignment]:
    return list(db.execute(select(Assignment).order_by(Assignment.created_at.desc())).scalars())


def target_label(db: Session, assignment: Assignment) -> str:
    if assignment.user_id:
        user = db.get(User, assignment.user_id)
        return user.email if user else "удалённый пользователь"
    group = db.get(Group, assignment.group_id) if assignment.group_id else None
    return f"Группа: {group.name}" if group else "удалённая группа"
