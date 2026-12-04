"""Назначение приложений пользователям и группам.

Назначение только показывает приложение в каталоге пользователя и отправляет
уведомление. Оно никогда не запускает загрузку или установку на устройстве.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from arc.audit import record as audit_record
from arc.catalog import latest_published_versions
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


def _pinned_version(pinned: dict[str, Version], assignment: Assignment) -> Version | None:
    if not assignment.version_id:
        return None
    version = pinned.get(assignment.version_id)
    if version is None or version.status != VersionStatus.PUBLISHED.value:
        return None
    return version


def visible_for_user(db: Session, user_id: str) -> list[AssignedApp]:
    """Назначенные приложения, которые пользователь действительно может увидеть (опубликованные).

    Число запросов не зависит от числа назначений: приложения, закреплённые версии
    и последние опубликованные версии загружаются пакетно.
    """
    assignments = active_for_user(db, user_id)
    if not assignments:
        return []
    app_ids = {assignment.app_id for assignment in assignments}
    apps = {app.id: app for app in db.execute(select(App).where(App.id.in_(app_ids))).scalars()}
    pinned_ids = {assignment.version_id for assignment in assignments if assignment.version_id}
    pinned = (
        {
            version.id: version
            for version in db.execute(select(Version).where(Version.id.in_(pinned_ids))).scalars()
        }
        if pinned_ids
        else {}
    )
    published = [
        app.id
        for app in apps.values()
        if app.status == AppStatus.PUBLISHED.value
        and any(
            assignment.app_id == app.id and _pinned_version(pinned, assignment) is None
            for assignment in assignments
        )
    ]
    latest = latest_published_versions(db, published)

    result: list[AssignedApp] = []
    for assignment in assignments:
        app = apps.get(assignment.app_id)
        if app is None or app.status != AppStatus.PUBLISHED.value:
            continue
        version = _pinned_version(pinned, assignment)
        if version is None:
            version = latest.get(app.id)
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


def target_labels(db: Session, assignments: list[Assignment]) -> dict[str, str]:
    """Подписи «кому назначено» для списка назначений: два запроса вместо запроса на строку."""
    user_ids = {item.user_id for item in assignments if item.user_id}
    group_ids = {item.group_id for item in assignments if item.group_id}
    emails = (
        dict(db.execute(select(User.id, User.email).where(User.id.in_(user_ids))).all()) if user_ids else {}
    )
    names = (
        dict(db.execute(select(Group.id, Group.name).where(Group.id.in_(group_ids))).all())
        if group_ids
        else {}
    )
    labels: dict[str, str] = {}
    for item in assignments:
        if item.user_id:
            labels[item.id] = emails.get(item.user_id, "удалённый пользователь")
        elif item.group_id and item.group_id in names:
            labels[item.id] = f"Группа: {names[item.group_id]}"
        else:
            labels[item.id] = "удалённая группа"
    return labels


def target_label(db: Session, assignment: Assignment) -> str:
    if assignment.user_id:
        user = db.get(User, assignment.user_id)
        return user.email if user else "удалённый пользователь"
    group = db.get(Group, assignment.group_id) if assignment.group_id else None
    return f"Группа: {group.name}" if group else "удалённая группа"
