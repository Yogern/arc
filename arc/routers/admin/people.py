"""Админ-панель: назначения, устройства, пользователи, группы, запросы на удаление данных."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session as OrmSession

from arc.assignments import AssignmentError, assign, list_all, target_labels
from arc.assignments import revoke as revoke_assignment
from arc.audit import record as audit_record
from arc.config import Settings
from arc.constants import ADMIN_ROLES, Role
from arc.deps import (
    Auth,
    get_auth,
    get_db,
    get_settings,
    get_store,
    read_form,
    require_admin,
    require_owner,
    require_reauth,
    require_writer,
)
from arc.devices import device_state, state_label
from arc.devices import revoke as revoke_device
from arc.models import (
    App,
    Assignment,
    AuditLog,
    AuthSession,
    DataDeletionRequest,
    Device,
    Group,
    GroupMember,
    Invite,
    User,
    Version,
    utcnow,
)
from arc.netutil import client_ip, user_agent
from arc.notifications import send_email
from arc.routers.auth import flash_and_redirect
from arc.security import generate_token, hash_token
from arc.settings_store import SettingsStore
from arc.templating import render

router = APIRouter(prefix="/admin", include_in_schema=False)

INVITE_TTL_HOURS = 72


def _ctx(request: Request, settings: Settings) -> dict[str, Any]:
    return {"ip": client_ip(request, settings), "user_agent": user_agent(request)}


# --- Назначения ---


@router.get("/assignments", response_class=HTMLResponse)
def assignments_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    assignments = list_all(db)
    apps = list(db.execute(select(App).order_by(App.name)).scalars())
    users = list(db.execute(select(User).where(User.is_active.is_(True)).order_by(User.email)).scalars())
    groups = list(db.execute(select(Group).order_by(Group.name)).scalars())
    versions = list(
        db.execute(
            select(Version).where(Version.status == "published").order_by(Version.published_at.desc())
        ).scalars()
    )
    labels = target_labels(db, assignments)
    return render(
        request,
        "admin/assignments.html",
        {
            "assignments": assignments,
            "apps": apps,
            "users": users,
            "groups": groups,
            "versions": versions,
            "target_label": lambda item: labels.get(item.id, ""),
            "app_by_id": {app.id: app for app in apps},
            "version_by_id": {version.id: version for version in versions},
        },
        auth=auth,
        db=db,
    )


@router.post("/assignments/new")
async def assignment_create(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    app = db.get(App, str(form.get("app_id") or ""))
    if app is None:
        return flash_and_redirect(auth, db, "/admin/assignments", "Выберите приложение.", "error")
    target_type = str(form.get("target_type") or "user")
    user = db.get(User, str(form.get("user_id") or "")) if target_type == "user" else None
    group = db.get(Group, str(form.get("group_id") or "")) if target_type == "group" else None
    version_id = str(form.get("version_id") or "").strip()
    version = db.get(Version, version_id) if version_id else None
    if target_type == "user" and user is None:
        return flash_and_redirect(auth, db, "/admin/assignments", "Выберите пользователя.", "error")
    if target_type == "group" and group is None:
        return flash_and_redirect(auth, db, "/admin/assignments", "Выберите группу.", "error")
    try:
        assignment = assign(
            db,
            app=app,
            actor=admin,
            user=user,
            group=group,
            version=version,
            note=str(form.get("note") or ""),
            ip=client_ip(request, settings),
        )
    except AssignmentError as exc:
        db.rollback()
        return flash_and_redirect(auth, db, "/admin/assignments", str(exc), "error")
    _ = assignment
    return flash_and_redirect(
        auth,
        db,
        "/admin/assignments",
        "Приложение назначено. Пользователь увидит его в своём каталоге; установка — только по его решению.",
    )


@router.post("/assignments/{assignment_id}/revoke")
async def assignment_revoke(
    assignment_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    assignment = db.get(Assignment, assignment_id)
    if assignment is None:
        raise HTTPException(status_code=404)
    revoke_assignment(db, assignment, admin, ip=client_ip(request, settings))
    return flash_and_redirect(auth, db, "/admin/assignments", "Назначение отменено.")


# --- Устройства ---


@router.get("/devices", response_class=HTMLResponse)
def devices_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    devices = list(db.execute(select(Device).order_by(Device.registered_at.desc())).scalars())
    threshold = int(store.get(db, "devices.online_threshold_seconds"))
    return render(
        request,
        "admin/devices.html",
        {
            "devices": devices,
            "threshold": threshold,
            "device_states": {device.id: device_state(device, threshold) for device in devices},
            "state_label": state_label,
        },
        auth=auth,
        db=db,
    )


@router.post("/devices/{device_id}/revoke")
async def device_revoke(
    device_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    device = db.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404)
    revoke_device(db, device, admin, ip=client_ip(request, settings))
    return flash_and_redirect(
        auth, db, "/admin/devices", "Регистрация устройства отозвана. Доступ к API запрещён."
    )


# --- Пользователи ---


@router.get("/users", response_class=HTMLResponse)
def users_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
    q: str = Query("", max_length=120),
) -> HTMLResponse:
    stmt = select(User)
    if q.strip():
        stmt = stmt.where(User.email.ilike(f"%{q.strip()}%"))
    users = list(db.execute(stmt.order_by(User.created_at.desc())).scalars())
    invites = list(
        db.execute(
            select(Invite).where(Invite.accepted_at.is_(None)).order_by(Invite.created_at.desc())
        ).scalars()
    )
    return render(
        request,
        "admin/users.html",
        {
            "users": users,
            "invites": invites,
            "q": q,
            "roles": list(Role),
            "invite_roles": _invite_roles(auth),
            "registration_mode": store.get(db, "security.registration_mode"),
        },
        auth=auth,
        db=db,
    )


def _invite_roles(auth: Auth) -> list[str]:
    if auth.is_owner:
        return [role.value for role in Role]
    if auth.can_write:
        return [Role.USER.value]
    return []


@router.post("/users/invite")
async def user_invite(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    email = str(form.get("email") or "").strip().lower()
    role = str(form.get("role") or Role.USER.value)
    if "@" not in email or len(email) > 254:
        return flash_and_redirect(
            auth, db, "/admin/users", "Укажите корректный адрес электронной почты.", "error"
        )
    if role not in _invite_roles(auth):
        return flash_and_redirect(
            auth, db, "/admin/users", "Недостаточно прав для выдачи этой роли.", "error"
        )
    if db.execute(select(User.id).where(User.email == email)).first():
        return flash_and_redirect(
            auth, db, "/admin/users", "Пользователь с таким адресом уже существует.", "error"
        )
    token = generate_token(32)
    invite = Invite(
        email=email,
        role=role,
        token_hash=hash_token(token),
        expires_at=utcnow() + timedelta(hours=INVITE_TTL_HOURS),
        created_by=admin.id,
    )
    db.add(invite)
    db.flush()
    audit_record(
        db,
        action="user.invited",
        actor=admin,
        entity_type="invite",
        entity_id=invite.id,
        details={"email": email, "role": role},
        **_ctx(request, settings),
    )
    link = f"{settings.app_base_url}/invite/{token}"
    sent = False
    if settings.smtp_configured and store.get(db, "notifications.email_enabled"):
        sent = send_email(
            settings,
            email,
            "Приглашение в каталог ARC",
            f"Администратор пригласил вас в каталог ARC.\n\nСсылка для создания аккаунта (действует {INVITE_TTL_HOURS} ч.):\n{link}\n",
        )
    db.commit()
    return render(
        request,
        "admin/invite_created.html",
        {"invite": invite, "link": link, "email_sent": sent},
        auth=auth,
        db=db,
    )


def _get_user_or_404(db: OrmSession, user_id: str) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404)
    return user


@router.get("/users/{user_id}", response_class=HTMLResponse)
def user_detail(
    user_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    user = _get_user_or_404(db, user_id)
    devices = list(db.execute(select(Device).where(Device.user_id == user.id)).scalars())
    assignments = list(db.execute(select(Assignment).where(Assignment.user_id == user.id)).scalars())
    groups = list(
        db.execute(
            select(Group)
            .join(GroupMember, GroupMember.group_id == Group.id)
            .where(GroupMember.user_id == user.id)
        ).scalars()
    )
    requests = list(
        db.execute(
            select(DataDeletionRequest)
            .where(DataDeletionRequest.user_id == user.id)
            .order_by(DataDeletionRequest.requested_at.desc())
        ).scalars()
    )
    owners = int(
        db.execute(
            select(func.count())
            .select_from(User)
            .where(User.role == Role.OWNER.value, User.is_active.is_(True))
        ).scalar_one()
    )
    return render(
        request,
        "admin/user_detail.html",
        {
            "target": user,
            "devices": devices,
            "assignments": assignments,
            "groups": groups,
            "requests": requests,
            "roles": list(Role),
            "is_last_owner": user.role == Role.OWNER.value and owners <= 1,
        },
        auth=auth,
        db=db,
    )


@router.post("/users/{user_id}/role")
async def user_role(
    user_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    target = _get_user_or_404(db, user_id)
    role = str(form.get("role") or "")
    if role not in {item.value for item in Role}:
        raise HTTPException(status_code=400)
    if target.id == admin.id:
        return flash_and_redirect(
            auth, db, f"/admin/users/{target.id}", "Нельзя изменить собственную роль.", "error"
        )
    if target.role == Role.OWNER.value and role != Role.OWNER.value:
        owners = int(
            db.execute(
                select(func.count())
                .select_from(User)
                .where(User.role == Role.OWNER.value, User.is_active.is_(True))
            ).scalar_one()
        )
        if owners <= 1:
            return flash_and_redirect(
                auth,
                db,
                f"/admin/users/{target.id}",
                "Нельзя снять права у единственного владельца.",
                "error",
            )
    old_role = target.role
    target.role = role
    target.updated_at = utcnow()
    audit_record(
        db,
        action="user.role_changed",
        actor=admin,
        entity_type="user",
        entity_id=target.id,
        details={"from": old_role, "to": role},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, f"/admin/users/{target.id}", "Роль изменена.")


@router.post("/users/{user_id}/status")
async def user_status(
    user_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    target = _get_user_or_404(db, user_id)
    active = str(form.get("active") or "") in {"1", "true", "on", "да"}
    if target.id == admin.id:
        return flash_and_redirect(
            auth, db, f"/admin/users/{target.id}", "Нельзя отключить собственный аккаунт.", "error"
        )
    if not active and target.role == Role.OWNER.value:
        owners = int(
            db.execute(
                select(func.count())
                .select_from(User)
                .where(User.role == Role.OWNER.value, User.is_active.is_(True))
            ).scalar_one()
        )
        if owners <= 1:
            return flash_and_redirect(
                auth, db, f"/admin/users/{target.id}", "Нельзя отключить единственного владельца.", "error"
            )
    target.is_active = active
    target.updated_at = utcnow()
    if not active:
        db.execute(AuthSession.__table__.delete().where(AuthSession.user_id == target.id))
    audit_record(
        db,
        action="user.status_changed",
        actor=admin,
        entity_type="user",
        entity_id=target.id,
        details={"active": active},
        **_ctx(request, settings),
    )
    return flash_and_redirect(
        auth,
        db,
        f"/admin/users/{target.id}",
        "Аккаунт активирован." if active else "Аккаунт отключён, сессии завершены.",
    )


@router.post("/users/{user_id}/mfa-reset")
async def user_mfa_reset(
    user_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    target = _get_user_or_404(db, user_id)
    if target.id == admin.id:
        return flash_and_redirect(
            auth,
            db,
            f"/admin/users/{target.id}",
            "Сбросьте MFA через настройки собственного аккаунта.",
            "error",
        )
    target.mfa_enabled = False
    target.mfa_secret_enc = None
    target.mfa_pending_secret_enc = None
    target.mfa_recovery_hashes = []
    target.updated_at = utcnow()
    audit_record(
        db,
        action="user.mfa_reset",
        actor=admin,
        entity_type="user",
        entity_id=target.id,
        **_ctx(request, settings),
    )
    return flash_and_redirect(
        auth, db, f"/admin/users/{target.id}", "MFA сброшена. Пользователь настроит её заново."
    )


@router.post("/users/{user_id}/delete")
async def user_delete(
    user_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    target = _get_user_or_404(db, user_id)
    if target.id == admin.id:
        return flash_and_redirect(
            auth, db, f"/admin/users/{target.id}", "Нельзя удалить собственный аккаунт.", "error"
        )
    if str(form.get("confirm") or "").strip().lower() != target.email:
        return flash_and_redirect(
            auth, db, f"/admin/users/{target.id}", "Введите email пользователя для подтверждения.", "error"
        )
    if target.role == Role.OWNER.value:
        owners = int(
            db.execute(
                select(func.count())
                .select_from(User)
                .where(User.role == Role.OWNER.value, User.is_active.is_(True))
            ).scalar_one()
        )
        if owners <= 1:
            return flash_and_redirect(
                auth, db, f"/admin/users/{target.id}", "Нельзя удалить единственного владельца.", "error"
            )
    email = target.email
    purge_user(db, target)
    audit_record(
        db,
        action="user.deleted",
        actor=admin,
        entity_type="user",
        entity_id=user_id,
        details={"email_hash": hash_token(email)[:16], "reason": str(form.get("reason") or "")[:200]},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/users", "Аккаунт и связанные данные удалены.")


def purge_user(db: OrmSession, target: User) -> None:
    """Удаляет аккаунт и персональные данные. Журнал аудита сохраняется без email."""
    db.execute(update(AuditLog).where(AuditLog.actor_user_id == target.id).values(actor_email=None))
    for request_row in db.execute(
        select(DataDeletionRequest).where(DataDeletionRequest.user_id == target.id)
    ).scalars():
        request_row.user_id = None
        request_row.email_snapshot = ""
        if request_row.status == "pending":
            request_row.status = "completed"
            request_row.processed_at = utcnow()
    db.delete(target)
    db.flush()


# --- Группы ---


@router.get("/groups", response_class=HTMLResponse)
def groups_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    groups = list(db.execute(select(Group).order_by(Group.name)).scalars())
    members = list(db.execute(select(GroupMember)).scalars())
    users = list(db.execute(select(User).where(User.is_active.is_(True)).order_by(User.email)).scalars())
    user_by_id = {user.id: user for user in users}
    membership: dict[str, list[User]] = {}
    for member in members:
        user = user_by_id.get(member.user_id)
        if user is not None:
            membership.setdefault(member.group_id, []).append(user)
    return render(
        request,
        "admin/groups.html",
        {"groups": groups, "membership": membership, "users": users},
        auth=auth,
        db=db,
    )


@router.post("/groups/new")
async def group_create(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    name = str(form.get("name") or "").strip()[:100]
    if not name:
        return flash_and_redirect(auth, db, "/admin/groups", "Укажите название группы.", "error")
    if db.execute(select(Group.id).where(Group.name == name)).first():
        return flash_and_redirect(
            auth, db, "/admin/groups", "Группа с таким названием уже существует.", "error"
        )
    group = Group(
        name=name, description=str(form.get("description") or "").strip()[:300], created_by=admin.id
    )
    db.add(group)
    db.flush()
    audit_record(
        db,
        action="group.created",
        actor=admin,
        entity_type="group",
        entity_id=group.id,
        details={"name": name},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/groups", "Группа создана.")


@router.post("/groups/{group_id}/members")
async def group_member_add(
    group_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    group = db.get(Group, group_id)
    user = db.get(User, str(form.get("user_id") or ""))
    if group is None or user is None:
        raise HTTPException(status_code=404)
    if db.get(GroupMember, (group.id, user.id)) is None:
        db.add(GroupMember(group_id=group.id, user_id=user.id))
        db.flush()
        audit_record(
            db,
            action="group.member_added",
            actor=admin,
            entity_type="group",
            entity_id=group.id,
            details={"user_id": user.id},
            **_ctx(request, settings),
        )
    return flash_and_redirect(auth, db, "/admin/groups", "Участник добавлен.")


@router.post("/groups/{group_id}/members/{user_id}/remove")
async def group_member_remove(
    group_id: str,
    user_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    member = db.get(GroupMember, (group_id, user_id))
    if member is not None:
        db.delete(member)
        db.flush()
        audit_record(
            db,
            action="group.member_removed",
            actor=admin,
            entity_type="group",
            entity_id=group_id,
            details={"user_id": user_id},
            **_ctx(request, settings),
        )
    return flash_and_redirect(auth, db, "/admin/groups", "Участник удалён из группы.")


@router.post("/groups/{group_id}/delete")
async def group_delete(
    group_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_writer)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    group = db.get(Group, group_id)
    if group is None:
        raise HTTPException(status_code=404)
    name = group.name
    db.delete(group)
    db.flush()
    audit_record(
        db,
        action="group.deleted",
        actor=admin,
        entity_type="group",
        entity_id=group_id,
        details={"name": name},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/groups", "Группа удалена. Назначения группы отменены.")


# --- Запросы на удаление данных ---


@router.get("/deletion-requests", response_class=HTMLResponse)
def deletion_requests(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    requests = list(
        db.execute(
            select(DataDeletionRequest).order_by(DataDeletionRequest.requested_at.desc()).limit(200)
        ).scalars()
    )
    return render(
        request,
        "admin/deletion_requests.html",
        {"requests": requests, "owners": [role.value for role in ADMIN_ROLES]},
        auth=auth,
        db=db,
    )


@router.post("/deletion-requests/{request_id}/complete")
async def deletion_complete(
    request_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    admin: Annotated[User, Depends(require_owner)],
    _reauth: Annotated[User, Depends(require_reauth)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[Any, Depends(read_form)],
) -> Response:
    _ = form
    row = db.get(DataDeletionRequest, request_id)
    if row is None or row.status != "pending":
        raise HTTPException(status_code=404)
    user = db.get(User, row.user_id) if row.user_id else None
    if user is None:
        row.status = "completed"
        row.processed_at = utcnow()
        row.processed_by = admin.id
        db.flush()
        return flash_and_redirect(auth, db, "/admin/deletion-requests", "Запрос закрыт: аккаунт уже удалён.")
    if user.id == admin.id:
        return flash_and_redirect(
            auth, db, "/admin/deletion-requests", "Нельзя обработать запрос собственного аккаунта.", "error"
        )
    purge_user(db, user)
    row.processed_by = admin.id
    audit_record(
        db,
        action="user.deletion_completed",
        actor=admin,
        entity_type="user",
        entity_id=user.id,
        details={"request_id": row.id},
        **_ctx(request, settings),
    )
    return flash_and_redirect(auth, db, "/admin/deletion-requests", "Данные пользователя удалены.")
