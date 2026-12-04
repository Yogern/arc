"""Устройства и назначения: добровольная регистрация, отзыв, отсутствие канала команд."""

from __future__ import annotations

import re

from sqlalchemy import func, select

from arc.constants import CONSENT_VERSION
from arc.models import App, Device, InstallEvent, Job, Notification, RegistrationCode, Version
from tests.conftest import (
    OWNER_EMAIL,
    OWNER_PASSWORD,
    USER_EMAIL,
    USER_PASSWORD,
    login_as,
    post_form,
)
from tests.signed_pe import build_pe, make_certificate, sign_pe
from tests.test_catalog import create_app, upload_inspect


def make_code(client, csrf: str) -> str:
    response = post_form(client, "/account/devices/code", {}, csrf)
    assert response.status_code == 200
    return re.search(r'id="registration-code">([A-Z0-9-]+)<', response.text).group(1)


def register(
    client, code: str, *, consent: bool = True, device_uid: str = "d" * 32, name: str = "Домашний ПК"
):
    return client.post(
        "/api/v1/devices/register",
        json={
            "code": code,
            "device_uid": device_uid,
            "name": name,
            "client_version": "0.1.0-test",
            "consent": consent,
            "consent_version": CONSENT_VERSION,
        },
    )


def test_privacy_info_lists_collected_data(client):
    response = client.get("/api/v1/privacy")
    assert response.status_code == 200
    data = response.json()
    assert data["service"] == "ARC"
    assert data["privacy_url"].endswith("/privacy")
    assert data["collected_fields"]
    assert "Содержимое файлов" in data["not_collected"]
    assert "command" not in data


def test_registration_requires_consent(client, plain_user):
    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    code = make_code(client, csrf)
    response = register(client, code, consent=False)
    assert response.status_code == 400
    assert "согласия" in response.json()["detail"].lower()


def test_registration_flow_and_one_time_code(client, plain_user, db):
    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    code = make_code(client, csrf)

    wrong = register(client, "AAAA-BBBB-CCCC")
    assert wrong.status_code == 400

    response = register(client, code)
    assert response.status_code == 201
    payload = response.json()
    token = payload["token"]
    assert token and payload["device_id"]

    again = register(client, code, device_uid="e" * 32)
    assert again.status_code == 400

    db.expire_all()
    assert (
        db.execute(
            select(func.count()).select_from(RegistrationCode).where(RegistrationCode.used_at.is_not(None))
        ).scalar_one()
        == 1
    )
    device = db.get(Device, payload["device_id"])
    assert device is not None
    assert device.name == "Домашний ПК"
    assert device.consent_version == CONSENT_VERSION
    assert token not in (device.token_hash or "")
    assert "token" not in device.__dict__


def test_registration_code_bruteforce_is_limited(client, plain_user):
    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    make_code(client, csrf)
    statuses = [register(client, f"AAAA-BBBB-{index:04d}").status_code for index in range(9)]
    assert 429 in statuses


def test_heartbeat_has_no_command_channel(client, plain_user):
    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    token = register(client, make_code(client, csrf)).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/devices/heartbeat", json={"client_version": "0.1.0-test"}, headers=headers
    )
    assert response.status_code == 200
    assert set(response.json()) == {"ok", "heartbeat_enabled", "heartbeat_interval_seconds", "server_time"}

    with_command = client.post(
        "/api/v1/devices/heartbeat",
        json={"client_version": "0.1.0-test", "command": "whoami"},
        headers=headers,
    )
    assert with_command.status_code == 422

    for path in (
        "/api/v1/devices/command",
        "/api/v1/devices/exec",
        "/api/v1/devices/launch",
        "/api/v1/commands",
    ):
        assert client.post(path, json={"cmd": "calc"}, headers=headers).status_code == 404


def test_unregistered_and_revoked_devices_get_no_data(client, plain_user, db):
    assert client.get("/api/v1/assignments").status_code == 401
    assert client.get("/api/v1/assignments", headers={"Authorization": "Bearer nope"}).status_code == 401

    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    token = register(client, make_code(client, csrf)).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/assignments", headers=headers).status_code == 200

    page = client.get("/account/devices")
    device_id = re.search(r'action="/account/devices/([0-9a-f]{32})/revoke"', page.text).group(1)
    revoke_csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    revoked = post_form(client, f"/account/devices/{device_id}/revoke", {}, revoke_csrf)
    assert revoked.status_code == 303

    assert client.get("/api/v1/assignments", headers=headers).status_code == 401
    assert client.post("/api/v1/devices/heartbeat", json={}, headers=headers).status_code == 401
    db.expire_all()
    assert db.get(Device, device_id).revoked_at is not None


def test_assignment_only_notifies_and_never_installs(client, owner, plain_user, db, store):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    admin_csrf = login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    signed = sign_pe(build_pe(b"payload"), *make_certificate())
    artifact_id = (
        upload_inspect(client, admin_csrf, "assigned.exe", signed).headers["location"].split("artifact=")[1]
    )
    created = create_app(client, admin_csrf, artifact_id, name="Назначаемое", slug="assigned-app")
    app_id = created.headers["location"].rsplit("/", 1)[1]
    version = db.execute(select(Version).where(Version.app_id == app_id)).scalar_one()
    post_form(client, f"/admin/versions/{version.id}/publish", {"ack_no_av": "on"}, admin_csrf)
    post_form(client, f"/admin/apps/{app_id}/status", {"action": "publish"}, admin_csrf)

    assigned = post_form(
        client,
        "/admin/assignments/new",
        {"app_id": app_id, "target_type": "user", "user_id": plain_user.id, "note": "Для работы"},
        admin_csrf,
    )
    assert assigned.status_code == 303
    db.expire_all()
    assert db.execute(select(func.count()).select_from(InstallEvent)).scalar_one() == 0
    assert db.execute(select(func.count()).select_from(Job)).scalar_one() == 0
    notifications = (
        db.execute(select(Notification).where(Notification.user_id == plain_user.id)).scalars().all()
    )
    assert len(notifications) == 1
    assert "Назначаемое" in notifications[0].title

    from tests.conftest import logout

    logout(client)
    user_csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    assert "Назначаемое" in client.get("/account/apps").text
    assert "Для работы" in client.get("/account/apps").text
    _ = user_csrf

    token = register(client, make_code(client, user_csrf)).json()["token"]
    listing = client.get("/api/v1/assignments", headers={"Authorization": f"Bearer {token}"}).json()
    assert len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["slug"] == "assigned-app"
    assert item["latest"]["file"]["sha256"] == version.artifact.sha256
    assert "install" not in item and "command" not in item and "launch" not in item

    # Статус установки появляется только после явного действия пользователя.
    event = client.post(
        "/api/v1/install-events",
        json={"version_id": version.id, "status": "downloaded", "detail": "пользователь нажал «Скачать»"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert event.status_code == 201
    db.expire_all()
    assert db.execute(select(func.count()).select_from(InstallEvent)).scalar_one() == 1


def test_unpublished_assignment_is_not_exposed(client, owner, plain_user, db, store):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    admin_csrf = login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    signed = sign_pe(build_pe(b"payload2"), *make_certificate())
    artifact_id = (
        upload_inspect(client, admin_csrf, "hidden.exe", signed).headers["location"].split("artifact=")[1]
    )
    created = create_app(client, admin_csrf, artifact_id, name="Скрытое", slug="hidden-app")
    app_id = created.headers["location"].rsplit("/", 1)[1]
    assigned = post_form(
        client,
        "/admin/assignments/new",
        {"app_id": app_id, "target_type": "user", "user_id": plain_user.id},
        admin_csrf,
    )
    assert assigned.status_code == 303

    from tests.conftest import logout

    logout(client)
    user_csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    token = register(client, make_code(client, user_csrf)).json()["token"]
    listing = client.get("/api/v1/assignments", headers={"Authorization": f"Bearer {token}"}).json()
    assert listing["items"] == []
    db.expire_all()
    assert db.get(App, app_id).status != "published"


def test_admin_sees_only_declared_device_fields(client, owner, plain_user, db, store):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    user_csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    register(client, make_code(client, user_csrf), name="Рабочий ноутбук")

    from tests.conftest import logout

    logout(client)
    login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    page = client.get("/admin/devices")
    assert page.status_code == 200
    assert "Рабочий ноутбук" in page.text
    assert "d" * 32 not in page.text  # случайный идентификатор устройства не показывается
    assert "token" not in page.text.lower()
    assert "команд" in page.text.lower() or "управлять" in page.text.lower()
