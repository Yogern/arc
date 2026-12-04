"""Вход, выход, MFA, повторное подтверждение пароля, приглашения и регистрация."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from arc.audit import record as audit_record
from arc.config import Settings
from arc.constants import CONSENT_VERSION, PRIVACY_NOTICE_VERSION, RegistrationMode, Role
from arc.deps import Auth, get_auth, get_db, get_settings, get_store, read_form
from arc.models import AuthSession, Invite, User, utcnow
from arc.netutil import client_ip, is_secure_request, user_agent
from arc.ratelimit import hit, reset
from arc.security import (
    decrypt_secret,
    dummy_verify,
    generate_token,
    hash_password,
    hash_recovery_code,
    hash_token,
    password_needs_rehash,
    validate_password_strength,
    verify_password,
    verify_totp,
)
from arc.settings_store import SettingsStore
from arc.templating import add_flash, render
from arc.urls import safe_next

router = APIRouter(include_in_schema=False)

LOCKOUT_THRESHOLD = 5
LOCKOUT_BASE_SECONDS = 60
LOCKOUT_MAX_SECONDS = 900


def session_ttl(store: SettingsStore, db: OrmSession) -> timedelta:
    """Срок жизни сессии из настроек безопасности."""
    return timedelta(hours=int(store.get(db, "security.session_ttl_hours")))


def create_session(
    db: OrmSession,
    request: Request,
    settings: Settings,
    store: SettingsStore,
    user: User,
    *,
    mfa_verified: bool,
    previous: AuthSession | None = None,
) -> tuple[AuthSession, str]:
    """Создаёт новую сессию (ротация) и удаляет прежнюю — защита от session fixation."""
    if previous is not None:
        db.delete(previous)
        db.flush()
    token = generate_token(32)
    now = utcnow()
    session = AuthSession(
        id=hash_token(token),
        user_id=user.id,
        csrf_token=generate_token(32),
        mfa_verified=mfa_verified,
        ip=client_ip(request, settings),
        user_agent=user_agent(request),
        flash=[],
        created_at=now,
        last_seen_at=now,
        expires_at=now + session_ttl(store, db),
    )
    db.add(session)
    db.flush()
    return session, token


def set_session_cookie(
    response: Response, request: Request, settings: Settings, token: str, ttl: timedelta
) -> None:
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=int(ttl.total_seconds()),
        httponly=True,
        secure=settings.cookie_secure or is_secure_request(request, settings),
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(settings.session_cookie_name, path="/")


def _default_target(user: User) -> str:
    return "/admin" if user.role_enum in {Role.OWNER, Role.EDITOR, Role.VIEWER} else "/account"


@router.get("/login", response_class=HTMLResponse)
def login_form(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
    next: str = Query("", max_length=300),
) -> Response:
    if auth.is_authenticated and auth.mfa_verified:
        return RedirectResponse(safe_next(next, _default_target(auth.user)), status_code=303)  # type: ignore[arg-type]
    if auth.is_authenticated and auth.session and not auth.session.mfa_verified:
        return RedirectResponse("/mfa", status_code=303)
    return render(
        request,
        "auth/login.html",
        {"next": safe_next(next, ""), "registration_mode": store.get(db, "security.registration_mode")},
        auth=auth,
        db=db,
    )


@router.post("/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    email = str(form.get("email") or "").strip().lower()
    password = str(form.get("password") or "")
    next_url = safe_next(str(form.get("next") or ""), "")
    ip = client_ip(request, settings)
    error = "Неверный адрес электронной почты или пароль."

    def fail(message: str, code: int = 400) -> HTMLResponse:
        return render(
            request,
            "auth/login.html",
            {
                "next": next_url,
                "email": email,
                "error": message,
                "registration_mode": store.get(db, "security.registration_mode"),
            },
            status_code=code,
            auth=auth,
            db=db,
        )

    if len(email) > 254 or len(password) > 256:
        return fail(error)

    ip_limit = hit(db, f"login:ip:{ip}", 20, 300, block_seconds=300)
    if not ip_limit.allowed:
        db.commit()
        return fail(f"Слишком много попыток входа. Повторите через {ip_limit.retry_after} сек.", 429)
    if email:
        account_limit = hit(db, f"login:acct:{email}", 10, 900, block_seconds=900)
        if not account_limit.allowed:
            db.commit()
            return fail(f"Слишком много попыток входа. Повторите через {account_limit.retry_after} сек.", 429)

    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none() if email else None
    now = utcnow()
    if user is not None and user.locked_until and user.locked_until > now:
        wait = int((user.locked_until - now).total_seconds()) + 1
        db.commit()
        return fail(f"Вход временно заблокирован после неудачных попыток. Повторите через {wait} сек.", 429)

    if user is None or not user.is_active or not verify_password(user.password_hash, password):
        if user is None:
            dummy_verify(password)
        else:
            user.failed_login_count += 1
            if user.failed_login_count >= LOCKOUT_THRESHOLD:
                delay = min(
                    LOCKOUT_MAX_SECONDS,
                    LOCKOUT_BASE_SECONDS * (2 ** (user.failed_login_count - LOCKOUT_THRESHOLD)),
                )
                user.locked_until = now + timedelta(seconds=delay)
        audit_record(
            db,
            action="auth.login_failed",
            actor_email=email or None,
            entity_type="user",
            entity_id=user.id if user else "",
            details={"reason": "invalid_credentials"},
            ip=ip,
            user_agent=user_agent(request),
        )
        db.commit()
        return fail(error, 401 if user is None or user.is_active else 403)

    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.failed_login_count = 0
    user.locked_until = None
    user.last_login_at = now
    reset(db, f"login:acct:{email}")

    _session, token = create_session(
        db, request, settings, store, user, mfa_verified=not user.mfa_enabled, previous=auth.session
    )
    audit_record(
        db,
        action="auth.login_success",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        details={"mfa": user.mfa_enabled},
        ip=ip,
        user_agent=user_agent(request),
    )
    db.commit()

    target = (
        "/mfa" + (f"?next={next_url}" if next_url else "")
        if user.mfa_enabled
        else (next_url or _default_target(user))
    )
    response = RedirectResponse(target, status_code=303)
    set_session_cookie(response, request, settings, token, session_ttl(store, db))
    return response


@router.get("/mfa", response_class=HTMLResponse)
def mfa_form(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    auth: Annotated[Auth, Depends(get_auth)],
    next: str = Query("", max_length=300),
) -> Response:
    if not auth.is_authenticated:
        return RedirectResponse("/login", status_code=303)
    if auth.session and auth.session.mfa_verified:
        return RedirectResponse(safe_next(next, _default_target(auth.user)), status_code=303)  # type: ignore[arg-type]
    return render(request, "auth/mfa.html", {"next": safe_next(next, "")}, auth=auth, db=db)


@router.post("/mfa", response_class=HTMLResponse)
async def mfa_submit(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    if not auth.is_authenticated or auth.session is None or auth.user is None:
        raise HTTPException(status_code=401)
    user = auth.user
    code = str(form.get("code") or "").strip()
    next_url = safe_next(str(form.get("next") or ""), "")

    limit = hit(db, f"mfa:{auth.session.id[:32]}", 10, 300, block_seconds=300)
    if not limit.allowed:
        db.commit()
        return render(
            request,
            "auth/mfa.html",
            {"next": next_url, "error": f"Слишком много попыток. Повторите через {limit.retry_after} сек."},
            status_code=429,
            auth=auth,
            db=db,
        )

    secret = decrypt_secret(settings, user.mfa_secret_enc)
    verified = False
    used_recovery = False
    if secret and verify_totp(secret, code):
        verified = True
    else:
        normalized = "".join(ch for ch in code.upper() if ch.isalnum())
        candidate = hash_recovery_code(normalized, settings)
        remaining = list(user.mfa_recovery_hashes or [])
        for index, stored in enumerate(remaining):
            if stored == candidate:
                verified = True
                used_recovery = True
                remaining.pop(index)
                user.mfa_recovery_hashes = remaining
                break

    if not verified:
        audit_record(
            db,
            action="auth.mfa_failed",
            actor=user,
            entity_type="user",
            entity_id=user.id,
            ip=client_ip(request, settings),
            user_agent=user_agent(request),
        )
        db.commit()
        return render(
            request,
            "auth/mfa.html",
            {"next": next_url, "error": "Неверный код подтверждения."},
            status_code=401,
            auth=auth,
            db=db,
        )

    _session, token = create_session(
        db, request, settings, store, user, mfa_verified=True, previous=auth.session
    )
    audit_record(
        db,
        action="auth.mfa_verified",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        details={"method": "recovery_code" if used_recovery else "totp"},
        ip=client_ip(request, settings),
    )
    db.commit()
    response = RedirectResponse(next_url or _default_target(user), status_code=303)
    set_session_cookie(response, request, settings, token, session_ttl(store, db))
    return response


@router.post("/logout")
async def logout(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    _ = form
    if auth.session is not None:
        if auth.user is not None:
            audit_record(
                db,
                action="auth.logout",
                actor=auth.user,
                entity_type="user",
                entity_id=auth.user.id,
                ip=client_ip(request, settings),
            )
        db.delete(auth.session)
        db.commit()
    response = RedirectResponse("/", status_code=303)
    clear_session_cookie(response, settings)
    return response


@router.get("/reauth", response_class=HTMLResponse)
def reauth_form(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    auth: Annotated[Auth, Depends(get_auth)],
    next: str = Query("", max_length=300),
) -> Response:
    if not auth.is_authenticated:
        return RedirectResponse("/login", status_code=303)
    return render(request, "auth/reauth.html", {"next": safe_next(next, "/account")}, auth=auth, db=db)


@router.post("/reauth", response_class=HTMLResponse)
async def reauth_submit(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    if not auth.is_authenticated or auth.user is None or auth.session is None:
        raise HTTPException(status_code=401)
    next_url = safe_next(str(form.get("next") or ""), "/account")
    limit = hit(db, f"reauth:{auth.user.id}", 10, 300, block_seconds=300)
    if not limit.allowed:
        db.commit()
        return render(
            request,
            "auth/reauth.html",
            {"next": next_url, "error": f"Слишком много попыток. Повторите через {limit.retry_after} сек."},
            status_code=429,
            auth=auth,
            db=db,
        )
    password = str(form.get("password") or "")
    if not verify_password(auth.user.password_hash, password):
        audit_record(
            db,
            action="auth.reauth_failed",
            actor=auth.user,
            entity_type="user",
            entity_id=auth.user.id,
            ip=client_ip(request, settings),
        )
        db.commit()
        return render(
            request,
            "auth/reauth.html",
            {"next": next_url, "error": "Неверный пароль."},
            status_code=401,
            auth=auth,
            db=db,
        )
    auth.session.reauth_at = utcnow()
    audit_record(
        db,
        action="auth.reauth_success",
        actor=auth.user,
        entity_type="user",
        entity_id=auth.user.id,
        ip=client_ip(request, settings),
    )
    db.commit()
    return RedirectResponse(next_url, status_code=303)


@router.get("/register", response_class=HTMLResponse)
def register_form(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> Response:
    if store.get(db, "security.registration_mode") != RegistrationMode.OPEN.value:
        raise HTTPException(status_code=404)
    if auth.is_authenticated:
        return RedirectResponse("/account", status_code=303)
    return render(request, "auth/register.html", {}, auth=auth, db=db)


@router.post("/register", response_class=HTMLResponse)
async def register_submit(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    if store.get(db, "security.registration_mode") != RegistrationMode.OPEN.value:
        raise HTTPException(status_code=404)
    ip = client_ip(request, settings)
    limit = hit(db, f"register:ip:{ip}", 10, 600, block_seconds=600)
    if not limit.allowed:
        db.commit()
        return render(
            request,
            "auth/register.html",
            {"error": f"Слишком много регистраций. Повторите через {limit.retry_after} сек."},
            status_code=429,
            auth=auth,
            db=db,
        )

    email = str(form.get("email") or "").strip().lower()
    display_name = str(form.get("display_name") or "").strip()[:120]
    password = str(form.get("password") or "")
    confirm = str(form.get("password_confirm") or "")
    consent = str(form.get("consent") or "") in {"on", "1", "true", "да"}
    errors: list[str] = []
    if "@" not in email or len(email) > 254:
        errors.append("Укажите корректный адрес электронной почты.")
    if password != confirm:
        errors.append("Пароли не совпадают.")
    errors.extend(validate_password_strength(password, email))
    if not consent:
        errors.append("Необходимо принять политику конфиденциальности.")
    if errors:
        db.commit()
        return render(
            request,
            "auth/register.html",
            {"error": " ".join(errors), "email": email, "display_name": display_name},
            status_code=400,
            auth=auth,
            db=db,
        )
    if db.execute(select(User.id).where(User.email == email)).first():
        db.commit()
        return render(
            request,
            "auth/register.html",
            {
                "error": "Аккаунт с таким адресом уже существует. Войдите или восстановите доступ у администратора."
            },
            status_code=400,
            auth=auth,
            db=db,
        )

    user = User(
        email=email,
        display_name=display_name,
        password_hash=hash_password(password),
        role=Role.USER.value,
        preferences={"privacy_accepted": PRIVACY_NOTICE_VERSION},
        last_login_at=utcnow(),
    )
    db.add(user)
    db.flush()
    _session, token = create_session(
        db, request, settings, store, user, mfa_verified=True, previous=auth.session
    )
    audit_record(
        db,
        action="auth.registered",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        details={"mode": "open", "consent_version": CONSENT_VERSION},
        ip=ip,
        user_agent=user_agent(request),
    )
    db.commit()
    response = RedirectResponse("/account", status_code=303)
    set_session_cookie(response, request, settings, token, session_ttl(store, db))
    return response


def _invite_or_404(db: OrmSession, token: str) -> Invite:
    invite = db.execute(select(Invite).where(Invite.token_hash == hash_token(token))).scalar_one_or_none()
    if invite is None or invite.accepted_at is not None or invite.expires_at <= utcnow():
        raise HTTPException(status_code=404)
    return invite


@router.get("/invite/{token}", response_class=HTMLResponse)
def invite_form(
    token: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    invite = _invite_or_404(db, token)
    return render(request, "auth/invite.html", {"invite": invite, "token": token}, auth=auth, db=db)


@router.post("/invite/{token}", response_class=HTMLResponse)
async def invite_submit(
    token: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
    form: Annotated[dict, Depends(read_form)],
) -> Response:
    invite = _invite_or_404(db, token)
    ip = client_ip(request, settings)
    limit = hit(db, f"invite:ip:{ip}", 10, 600, block_seconds=600)
    if not limit.allowed:
        db.commit()
        return render(
            request,
            "auth/invite.html",
            {"invite": invite, "token": token, "error": "Слишком много попыток. Повторите позже."},
            status_code=429,
            auth=auth,
            db=db,
        )
    password = str(form.get("password") or "")
    confirm = str(form.get("password_confirm") or "")
    display_name = str(form.get("display_name") or "").strip()[:120]
    errors: list[str] = []
    if password != confirm:
        errors.append("Пароли не совпадают.")
    errors.extend(validate_password_strength(password, invite.email))
    if errors:
        db.commit()
        return render(
            request,
            "auth/invite.html",
            {"invite": invite, "token": token, "error": " ".join(errors), "display_name": display_name},
            status_code=400,
            auth=auth,
            db=db,
        )
    if db.execute(select(User.id).where(User.email == invite.email)).first():
        invite.accepted_at = utcnow()
        db.commit()
        return RedirectResponse("/login", status_code=303)

    user = User(
        email=invite.email,
        display_name=display_name,
        password_hash=hash_password(password),
        role=invite.role,
        preferences={"privacy_accepted": PRIVACY_NOTICE_VERSION},
        last_login_at=utcnow(),
    )
    db.add(user)
    db.flush()
    invite.accepted_at = utcnow()
    _session, session_token = create_session(
        db, request, settings, store, user, mfa_verified=True, previous=auth.session
    )
    audit_record(
        db,
        action="auth.invite_accepted",
        actor=user,
        entity_type="user",
        entity_id=user.id,
        details={"role": user.role, "invite_id": invite.id},
        ip=ip,
        user_agent=user_agent(request),
    )
    db.commit()
    response = RedirectResponse(_default_target(user), status_code=303)
    set_session_cookie(response, request, settings, session_token, session_ttl(store, db))
    return response


def flash_and_redirect(
    auth: Auth, db: OrmSession, url: str, message: str, kind: str = "success"
) -> RedirectResponse:
    add_flash(auth, message, kind)
    db.commit()
    return RedirectResponse(url, status_code=303)


__all__ = [
    "router",
    "create_session",
    "set_session_cookie",
    "clear_session_cookie",
    "flash_and_redirect",
    "session_ttl",
]
