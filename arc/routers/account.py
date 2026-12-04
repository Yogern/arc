"""Личный кабинет: назначенные приложения, устройства, уведомления, настройки, MFA, данные."""

from __future__ import annotations

import base64
import json
from typing import Annotated

import segno
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from arc.assignments import visible_for_user
from arc.audit import record as audit_record
from arc.catalog import download_url
from arc.config import Settings
from arc.constants import (
    ADMIN_ROLES,
    DEVICE_COLLECTED_FIELDS,
    PRIVACY_NOTICE_VERSION,
    AppStatus,
)
from arc.deps import (
    Auth,
    Forbidden,
    get_auth,
    get_db,
    get_settings,
    get_store,
    read_form,
    require_user,
    verify_csrf_header,
)
from arc.devices import (
    REGISTRATION_CODE_TTL,
    create_registration_code,
    device_state,
    set_heartbeat,
    state_label,
    user_devices,
)
from arc.devices import (
    revoke as revoke_device,
)
from arc.models import (
    Assignment,
    DataDeletionRequest,
    Device,
    DownloadEvent,
    Favorite,
    InstallEvent,
    User,
    utcnow,
)
from arc.netutil import client_ip
from arc.notifications import list_for_user, mark_read
from arc.routers.auth import create_session, flash_and_redirect, session_ttl, set_session_cookie
from arc.security import (
    decrypt_secret,
    encrypt_secret,
    generate_recovery_codes,
    generate_totp_secret,
    hash_password,
    hash_recovery_code,
    otpauth_uri,
    validate_password_strength,
    verify_password,
    verify_totp,
)
from arc.settings_store import SettingsStore
from arc.templating import DEFAULT_PREFS, PREF_CHOICES, normalize_prefs, render

router = APIRouter(prefix="/account", include_in_schema=False)


def _threshold(store: SettingsStore, db: OrmSession) -> int:
    return int(store.get(db, "devices.online_threshold_seconds"))


@router.get("", response_class=HTMLResponse)
def overview(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    assigned = visible_for_user(db, user.id)
    devices = [d for d in user_devices(db, user.id) if d.revoked_at is None]
    notifications = list_for_user(db, user.id, limit=5)
    return render(
        request,
        "account/overview.html",
        {
            "assigned": assigned,
            "devices": devices,
            "device_states": {d.id: device_state(d, _threshold(store, db)) for d in devices},
            "state_label": state_label,
            "notifications": notifications,
            "mfa_required": user.role_enum in ADMIN_ROLES
            and store.get(db, "security.require_mfa_for_admins"),
        },
        auth=auth,
        db=db,
    )


@router.get("/apps", response_class=HTMLResponse)
def assigned_apps(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    assigned = visible_for_user(db, user.id)
    return render(
        request,
        "account/apps.html",
        {"assigned": assigned, "download_url": lambda artifact: download_url(artifact, settings)},
        auth=auth,
        db=db,
    )


# --- Устройства ---


@router.get("/devices", response_class=HTMLResponse)
def devices_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    devices = user_devices(db, user.id)
    threshold = _threshold(store, db)
    return render(
        request,
        "account/devices.html",
        {
            "devices": devices,
            "device_states": {d.id: device_state(d, threshold) for d in devices},
            "state_label": state_label,
            "collected_fields": DEVICE_COLLECTED_FIELDS,
            "consent_version": PRIVACY_NOTICE_VERSION,
            "code_ttl_minutes": int(REGISTRATION_CODE_TTL.total_seconds() // 60),
            "heartbeat_interval": store.get(db, "devices.heartbeat_interval_seconds"),
        },
        auth=auth,
        db=db,
    )


@router.post("/devices/code", response_class=HTMLResponse)
async def create_code(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> HTMLResponse:
    _ = form
    code = create_registration_code(db, user, created_by=user)
    audit_record(
        db,
        action="device.code_created",
        actor=user,
        entity_type="registration_code",
        details={"ttl_minutes": int(REGISTRATION_CODE_TTL.total_seconds() // 60)},
        ip=client_ip(request, settings),
    )
    db.commit()
    devices = user_devices(db, user.id)
    threshold = _threshold(store, db)
    return render(
        request,
        "account/devices.html",
        {
            "devices": devices,
            "device_states": {d.id: device_state(d, threshold) for d in devices},
            "state_label": state_label,
            "collected_fields": DEVICE_COLLECTED_FIELDS,
            "consent_version": PRIVACY_NOTICE_VERSION,
            "code_ttl_minutes": int(REGISTRATION_CODE_TTL.total_seconds() // 60),
            "heartbeat_interval": store.get(db, "devices.heartbeat_interval_seconds"),
            "new_code": code,
        },
        auth=auth,
        db=db,
    )


@router.post("/devices/{device_id}/revoke")
async def revoke_own_device(
    device_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    _ = form
    device = db.get(Device, device_id)
    if device is None or device.user_id != user.id:
        raise HTTPException(status_code=404)
    revoke_device(db, device, user, ip=client_ip(request, settings))
    return flash_and_redirect(auth, db, "/account/devices", "Регистрация устройства отозвана.")


@router.post("/devices/{device_id}/heartbeat")
async def toggle_heartbeat(
    device_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    device = db.get(Device, device_id)
    if device is None or device.user_id != user.id:
        raise HTTPException(status_code=404)
    enabled = str(form.get("enabled") or "") in {"on", "1", "true", "да"}
    set_heartbeat(db, device, enabled)
    audit_record(
        db,
        action="device.heartbeat_changed",
        actor=user,
        entity_type="device",
        entity_id=device.id,
        details={"enabled": enabled},
        ip=client_ip(request, settings),
    )
    message = (
        "Клиент будет сообщать о своей активности." if enabled else "Клиент больше не отправляет heartbeat."
    )
    return flash_and_redirect(auth, db, "/account/devices", message)


# --- Уведомления ---


@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    return render(
        request,
        "account/notifications.html",
        {"notifications": list_for_user(db, user.id)},
        auth=auth,
        db=db,
    )


@router.post("/notifications/read")
async def notifications_read(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    notification_id = str(form.get("id") or "") or None
    mark_read(db, user.id, notification_id)
    return flash_and_redirect(auth, db, "/account/notifications", "Уведомления отмечены прочитанными.")


# --- Настройки интерфейса ---


@router.get("/preferences", response_class=HTMLResponse)
def preferences_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    return render(
        request,
        "account/preferences.html",
        {"prefs": normalize_prefs(user.preferences), "defaults": DEFAULT_PREFS, "choices": PREF_CHOICES},
        auth=auth,
        db=db,
    )


@router.post("/preferences")
async def preferences_save(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    prefs = normalize_prefs(user.preferences)
    for key, allowed in PREF_CHOICES.items():
        value = str(form.get(key) or "").strip()
        if value in allowed:
            prefs[key] = value
    user.preferences = prefs
    user.updated_at = utcnow()
    audit_record(
        db,
        action="user.preferences_changed",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        details=prefs,
    )
    return flash_and_redirect(auth, db, "/account/preferences", "Настройки сохранены.")


# --- Избранное ---


@router.post("/favorites/{app_id}")
def toggle_favorite(
    app_id: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    _csrf: Annotated[None, Depends(verify_csrf_header)],
) -> JSONResponse:
    from arc.models import App

    app = db.get(App, app_id)
    if app is None or app.status != AppStatus.PUBLISHED.value:
        raise HTTPException(status_code=404)
    existing = db.get(Favorite, (user.id, app_id))
    if existing is None:
        db.add(Favorite(user_id=user.id, app_id=app_id))
        favorited = True
    else:
        db.delete(existing)
        favorited = False
    db.commit()
    _ = request
    return JSONResponse({"favorited": favorited})


# --- MFA ---


@router.get("/mfa/setup", response_class=HTMLResponse)
def mfa_setup(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    if user.mfa_enabled:
        return render(request, "account/mfa_status.html", {}, auth=auth, db=db)  # type: ignore[return-value]
    secret = decrypt_secret(settings, user.mfa_pending_secret_enc)
    if not secret:
        secret = generate_totp_secret()
        user.mfa_pending_secret_enc = encrypt_secret(settings, secret)
        db.commit()
    uri = otpauth_uri(secret, user.email)
    qr = segno.make(uri, error="m")
    svg = qr.svg_inline(scale=4, border=2, omitsize=True)
    data_uri = "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return render(
        request,
        "account/mfa_setup.html",
        {
            "secret": secret,
            "qr_data_uri": data_uri,
            "uri": uri,
            "required": user.role_enum in ADMIN_ROLES and store.get(db, "security.require_mfa_for_admins"),
        },
        auth=auth,
        db=db,
    )


@router.post("/mfa/setup")
async def mfa_setup_submit(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    if user.mfa_enabled:
        raise HTTPException(status_code=400)
    secret = decrypt_secret(settings, user.mfa_pending_secret_enc)
    code = str(form.get("code") or "")
    if not secret or not verify_totp(secret, code):
        return render(
            request,
            "account/mfa_setup.html",
            {
                "secret": secret or "",
                "qr_data_uri": "",
                "uri": "",
                "error": "Код не подошёл. Проверьте время на устройстве и повторите.",
                "required": False,
            },
            status_code=400,
            auth=auth,
            db=db,
        )
    codes = generate_recovery_codes()
    user.mfa_secret_enc = encrypt_secret(settings, secret)
    user.mfa_pending_secret_enc = None
    user.mfa_recovery_hashes = [hash_recovery_code(item, settings) for item in codes]
    user.mfa_enabled = True
    user.updated_at = utcnow()
    if auth.session is not None:
        auth.session.mfa_verified = True
    audit_record(
        db,
        action="auth.mfa_enabled",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        details={"recovery_codes": len(codes)},
        ip=client_ip(request, settings),
    )
    db.commit()
    return render(request, "account/mfa_recovery.html", {"codes": codes}, auth=auth, db=db)


@router.post("/mfa/disable")
async def mfa_disable(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    if not user.mfa_enabled:
        raise HTTPException(status_code=400)
    if user.role_enum in ADMIN_ROLES and store.get(db, "security.require_mfa_for_admins"):
        raise Forbidden("Для администраторов MFA обязателен. Отключить его может владелец в настройках.")
    password = str(form.get("password") or "")
    if not verify_password(user.password_hash, password):
        return render(
            request,
            "account/mfa_status.html",
            {"error": "Неверный пароль."},
            status_code=401,
            auth=auth,
            db=db,
        )
    user.mfa_enabled = False
    user.mfa_secret_enc = None
    user.mfa_pending_secret_enc = None
    user.mfa_recovery_hashes = []
    user.updated_at = utcnow()
    audit_record(
        db,
        action="auth.mfa_disabled",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        ip=client_ip(request, settings),
    )
    return flash_and_redirect(auth, db, "/account", "Двухфакторная аутентификация отключена.")


# --- Пароль ---


@router.get("/password", response_class=HTMLResponse)
def password_form(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    return render(request, "account/password.html", {}, auth=auth, db=db)


@router.post("/password")
async def password_change(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    current = str(form.get("current_password") or "")
    new = str(form.get("new_password") or "")
    confirm = str(form.get("new_password_confirm") or "")
    errors: list[str] = []
    if not verify_password(user.password_hash, current):
        errors.append("Текущий пароль указан неверно.")
    if new != confirm:
        errors.append("Новые пароли не совпадают.")
    errors.extend(validate_password_strength(new, user.email))
    if errors:
        return render(
            request, "account/password.html", {"error": " ".join(errors)}, status_code=400, auth=auth, db=db
        )
    user.password_hash = hash_password(new)
    user.updated_at = utcnow()
    session, token = create_session(
        db, request, settings, store, user, mfa_verified=True, previous=auth.session
    )
    # Сообщение кладём в новую сессию: после ротации cookie прежней сессии уже нет.
    session.flash = [{"message": "Пароль изменён.", "kind": "success"}]
    audit_record(
        db,
        action="auth.password_changed",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        ip=client_ip(request, settings),
    )
    db.commit()
    response = RedirectResponse("/account", status_code=303)
    set_session_cookie(response, request, settings, token, session_ttl(store, db))
    return response


# --- Приватность и данные ---


@router.get("/privacy", response_class=HTMLResponse)
def privacy_page(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    pending = db.execute(
        select(DataDeletionRequest).where(
            DataDeletionRequest.user_id == user.id, DataDeletionRequest.status == "pending"
        )
    ).scalar_one_or_none()
    return render(
        request,
        "account/privacy.html",
        {
            "pending_request": pending,
            "collected_fields": DEVICE_COLLECTED_FIELDS,
            "notice_version": PRIVACY_NOTICE_VERSION,
            "ip_retention_days": store.get(db, "privacy.ip_retention_days"),
            "audit_retention_days": store.get(db, "privacy.audit_retention_days"),
        },
        auth=auth,
        db=db,
    )


@router.get("/privacy/export")
def export_data(
    db: Annotated[OrmSession, Depends(get_db)],
    user: Annotated[User, Depends(require_user)],
) -> Response:
    """Выгружает данные аккаунта в JSON (без секретов)."""
    devices = user_devices(db, user.id)
    assignments = list(
        db.execute(
            select(Assignment).where(Assignment.user_id == user.id).order_by(Assignment.created_at)
        ).scalars()
    )
    downloads = list(
        db.execute(
            select(DownloadEvent).where(DownloadEvent.user_id == user.id).order_by(DownloadEvent.created_at)
        ).scalars()
    )
    device_ids = [d.id for d in devices]
    installs = (
        list(db.execute(select(InstallEvent).where(InstallEvent.device_id.in_(device_ids))).scalars())
        if device_ids
        else []
    )
    payload = {
        "exported_at": utcnow().isoformat(),
        "account": {
            "id": user.id,
            "email": user.email,
            "display_name": user.display_name,
            "role": user.role,
            "created_at": user.created_at.isoformat(),
            "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
            "preferences": normalize_prefs(user.preferences),
            "mfa_enabled": user.mfa_enabled,
        },
        "devices": [
            {
                "id": d.id,
                "name": d.name,
                "client_version": d.client_version,
                "registered_at": d.registered_at.isoformat(),
                "last_seen_at": d.last_seen_at.isoformat() if d.last_seen_at else None,
                "revoked_at": d.revoked_at.isoformat() if d.revoked_at else None,
                "heartbeat_enabled": d.heartbeat_enabled,
            }
            for d in devices
        ],
        "assignments": [
            {
                "id": a.id,
                "app_id": a.app_id,
                "created_at": a.created_at.isoformat(),
                "revoked_at": a.revoked_at.isoformat() if a.revoked_at else None,
            }
            for a in assignments
        ],
        "downloads": [{"version_id": d.version_id, "at": d.created_at.isoformat()} for d in downloads],
        "install_events": [
            {"version_id": e.version_id, "status": e.status, "at": e.created_at.isoformat()} for e in installs
        ],
        "notifications": [
            {"title": n.title, "body": n.body, "created_at": n.created_at.isoformat()}
            for n in list_for_user(db, user.id)
        ],
    }
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    return Response(
        data,
        media_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="arc-account-export.json"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/privacy/delete-request")
async def request_deletion(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    existing = db.execute(
        select(DataDeletionRequest).where(
            DataDeletionRequest.user_id == user.id, DataDeletionRequest.status == "pending"
        )
    ).scalar_one_or_none()
    if existing is not None:
        return flash_and_redirect(auth, db, "/account/privacy", "Запрос уже отправлен.", "info")
    if str(form.get("confirm") or "").strip().upper() != "УДАЛИТЬ":
        return flash_and_redirect(
            auth, db, "/account/privacy", "Введите слово УДАЛИТЬ для подтверждения.", "error"
        )
    note = str(form.get("note") or "").strip()[:500]
    db.add(DataDeletionRequest(user_id=user.id, email_snapshot=user.email, status="pending", note=note))
    user.deletion_requested_at = utcnow()
    audit_record(
        db,
        action="user.deletion_requested",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        ip=client_ip(request, settings),
    )
    return flash_and_redirect(
        auth,
        db,
        "/account/privacy",
        "Запрос на удаление данных отправлен владельцу каталога. Вы можете отменить его, пока он не обработан.",
        "info",
    )


@router.post("/privacy/delete-cancel")
async def cancel_deletion(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    user: Annotated[User, Depends(require_user)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    _ = form
    pending = db.execute(
        select(DataDeletionRequest).where(
            DataDeletionRequest.user_id == user.id, DataDeletionRequest.status == "pending"
        )
    ).scalar_one_or_none()
    if pending is not None:
        pending.status = "cancelled"
        pending.processed_at = utcnow()
        user.deletion_requested_at = None
        audit_record(
            db,
            action="user.deletion_cancelled",
            actor=user,
            entity_type="user",
            entity_id=user.id,
            ip=client_ip(request, settings),
        )
    return flash_and_redirect(auth, db, "/account/privacy", "Запрос на удаление отменён.")


__all__ = ["router"]
