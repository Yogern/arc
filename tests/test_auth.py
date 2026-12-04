"""Вход, выход, сессии, права ролей, CSRF, ограничение попыток, MFA."""

from __future__ import annotations

import re

from sqlalchemy import select

from arc.constants import Role
from arc.models import AuthSession, User
from arc.security import (
    encrypt_secret,
    generate_recovery_codes,
    generate_totp_secret,
    hash_password,
    hash_recovery_code,
    totp_code,
)
from tests.conftest import (
    OWNER_EMAIL,
    OWNER_PASSWORD,
    USER_EMAIL,
    USER_PASSWORD,
    VIEWER_EMAIL,
    VIEWER_PASSWORD,
    csrf_token,
    login,
    login_as,
    logout,
    post_form,
)


def test_login_and_logout(client, owner):
    response = login(client, OWNER_EMAIL, OWNER_PASSWORD)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie

    page = client.get("/account")
    assert page.status_code == 200
    assert "Выйти" in page.text

    logout(client)
    assert client.get("/account", follow_redirects=False).status_code == 303


def test_login_error_is_same_for_unknown_account(client, owner):
    existing = login(client, OWNER_EMAIL, "wrong-password-123")
    unknown = login(client, "nobody@example.org", "wrong-password-123")
    assert existing.status_code == unknown.status_code == 401
    marker = "Неверный адрес электронной почты или пароль"
    assert marker in existing.text and marker in unknown.text
    # В ответе нет сведений о существовании аккаунта, хешах и внутренних деталях.
    for text in (existing.text, unknown.text):
        assert "$argon2" not in text and "Traceback" not in text


def test_login_requires_csrf_token(client, owner):
    client.get("/login")
    response = client.post(
        "/login",
        data={"email": OWNER_EMAIL, "password": OWNER_PASSWORD},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert "CSRF" in response.text


def test_login_rejects_foreign_origin(client, owner):
    page = client.get("/login")
    token = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    response = client.post(
        "/login",
        data={"email": OWNER_EMAIL, "password": OWNER_PASSWORD, "_csrf": token},
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert response.status_code == 403


def test_session_rotation_on_login(client, owner, db):
    login(client, OWNER_EMAIL, OWNER_PASSWORD)
    first_cookie = client.cookies.get("arc_session")
    assert first_cookie
    logout(client)
    login(client, OWNER_EMAIL, OWNER_PASSWORD)
    second_cookie = client.cookies.get("arc_session")
    assert second_cookie and second_cookie != first_cookie
    assert db.execute(select(AuthSession)).scalars().all().__len__() == 1


def test_login_rate_limited_by_ip(client, owner):
    statuses = []
    for _ in range(25):
        statuses.append(login(client, OWNER_EMAIL, "wrong-password-123").status_code)
    assert 429 in statuses
    assert statuses[-1] == 429


def test_account_lockout_after_failures(client, owner, db):
    for _ in range(5):
        login(client, OWNER_EMAIL, "wrong-password-123")
    db.expire_all()
    user = db.execute(select(User).where(User.email == OWNER_EMAIL)).scalar_one()
    assert user.locked_until is not None
    response = login(client, OWNER_EMAIL, OWNER_PASSWORD)
    assert response.status_code == 429


def test_anonymous_cannot_open_admin_or_account(client, owner):
    for path in ("/admin", "/admin/apps", "/admin/settings", "/account", "/account/devices"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/login")


def test_user_role_cannot_open_admin(client, plain_user):
    login_as(client, USER_EMAIL, USER_PASSWORD)
    response = client.get("/admin", follow_redirects=False)
    assert response.status_code == 403
    assert "администраторам" in response.text


def test_viewer_can_read_but_not_write(client, viewer, owner, store, db):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    csrf = login_as(client, VIEWER_EMAIL, VIEWER_PASSWORD)
    assert client.get("/admin/apps").status_code == 200
    response = post_form(client, "/admin/apps/new", {"name": "X", "category": "Утилиты"}, csrf)
    assert response.status_code == 403
    assert "Наблюдатель" in response.text
    assert client.get("/admin/settings", follow_redirects=False).status_code == 403


def test_editor_cannot_change_roles_or_settings(client, db, store):
    store.set(db, "security.require_mfa_for_admins", False, None)
    editor = User(
        email="editor@example.org",
        password_hash=hash_password("Editor-Password-2026!"),
        role=Role.EDITOR.value,
        is_active=True,
    )
    db.add(editor)
    db.commit()
    csrf = login_as(client, "editor@example.org", "Editor-Password-2026!")
    assert client.get("/admin/apps/new").status_code == 200
    assert client.get("/admin/settings", follow_redirects=False).status_code == 403
    response = post_form(client, f"/admin/users/{editor.id}/role", {"role": Role.OWNER.value}, csrf)
    assert response.status_code == 403


def test_csrf_required_for_session_forms(client, owner):
    login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    response = client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert response.status_code == 403


def test_admin_mfa_required_for_panel(client, owner, store, db):
    login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    response = client.get("/admin", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/account/mfa/setup"


def test_admin_mfa_setup_and_login(client, owner, db, settings):
    csrf = login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    page = client.get("/account/mfa/setup")
    secret = re.search(r'id="mfa-secret" value="([^"]+)"', page.text).group(1)
    code = totp_code(secret)
    response = post_form(client, "/account/mfa/setup", {"code": code}, csrf)
    assert response.status_code == 200
    assert "Резервные коды" in response.text

    db.expire_all()
    user = db.execute(select(User).where(User.email == OWNER_EMAIL)).scalar_one()
    assert user.mfa_enabled is True
    assert len(user.mfa_recovery_hashes) == 8

    assert client.get("/admin").status_code == 200

    logout(client)
    response = login(client, OWNER_EMAIL, OWNER_PASSWORD)
    assert response.headers["location"].startswith("/mfa")
    assert client.get("/admin", follow_redirects=False).status_code == 303

    page = client.get("/mfa")
    token = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    wrong = client.post(
        "/mfa",
        data={"code": "000000", "_csrf": token},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert wrong.status_code == 401
    right = client.post(
        "/mfa",
        data={"code": totp_code(secret), "_csrf": token},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert right.status_code == 303
    assert client.get("/admin").status_code == 200


def test_mfa_recovery_code_works_once(client, owner, db, settings):
    secret = generate_totp_secret()
    codes = generate_recovery_codes(2)
    owner.mfa_enabled = True
    owner.mfa_secret_enc = encrypt_secret(settings, secret)
    owner.mfa_recovery_hashes = [hash_recovery_code(code, settings) for code in codes]
    db.commit()

    login(client, OWNER_EMAIL, OWNER_PASSWORD)
    page = client.get("/mfa")
    token = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    response = client.post(
        "/mfa",
        data={"code": codes[0], "_csrf": token},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    db.expire_all()
    user = db.execute(select(User).where(User.email == OWNER_EMAIL)).scalar_one()
    assert len(user.mfa_recovery_hashes) == 1


def test_reauth_required_for_owner_operations(client, owner, plain_user, db):
    csrf = login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    page = client.get("/account/mfa/setup")
    secret = re.search(r'id="mfa-secret" value="([^"]+)"', page.text).group(1)
    post_form(client, "/account/mfa/setup", {"code": totp_code(secret)}, csrf)

    response = client.get("/admin/audit/export", follow_redirects=False)
    assert response.status_code == 200  # чтение не требует подтверждения

    backup = client.post(
        "/admin/backups/new",
        data={"_csrf": csrf},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert backup.status_code == 303  # создание копии не требует reauth

    target = client.post(
        "/admin/groups/new",
        data={"name": "Тест", "_csrf": csrf},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert target.status_code == 303

    target_id = plain_user.id
    response = client.post(
        f"/admin/users/{target_id}/role",
        data={"role": Role.EDITOR.value, "_csrf": csrf},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/reauth")

    page = client.get("/reauth?next=/admin/users")
    token = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    response = client.post(
        "/reauth",
        data={"password": OWNER_PASSWORD, "next": "/admin/users", "_csrf": token},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    csrf = csrf_token(client, "/admin/users")
    response = post_form(client, f"/admin/users/{target_id}/role", {"role": Role.EDITOR.value}, csrf)
    assert response.status_code == 303
    assert "Роль изменена" in client.get(f"/admin/users/{target_id}").text

    # Повторное подтверждение действует ограниченное время и не продлевается само.
    db.expire_all()
    other = db.execute(select(User).where(User.email == USER_EMAIL)).scalar_one()
    assert other.role == Role.EDITOR.value


def test_open_redirect_blocked(client, owner):
    page = client.get("/login?next=https://evil.example/")
    token = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    response = client.post(
        "/login",
        data={
            "email": OWNER_EMAIL,
            "password": OWNER_PASSWORD,
            "next": "https://evil.example/",
            "_csrf": token,
        },
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/admin"


def test_registration_closed_by_default(client):
    assert client.get("/register").status_code == 404
    page = client.get("/login")
    token = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    response = client.post(
        "/register",
        data={
            "email": "new@example.org",
            "password": "Some-Password-2026!",
            "password_confirm": "Some-Password-2026!",
            "consent": "on",
            "_csrf": token,
        },
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 404


def test_open_registration_requires_consent(client, store, db):
    store.set(db, "security.registration_mode", "open", None)
    db.commit()
    page = client.get("/register")
    token = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    response = client.post(
        "/register",
        data={
            "email": "new@example.org",
            "password": "Some-Password-2026!",
            "password_confirm": "Some-Password-2026!",
            "_csrf": token,
        },
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "политику конфиденциальности" in response.text

    response = client.post(
        "/register",
        data={
            "email": "new@example.org",
            "password": "Some-Password-2026!",
            "password_confirm": "Some-Password-2026!",
            "consent": "on",
            "_csrf": token,
        },
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/account").status_code == 200
