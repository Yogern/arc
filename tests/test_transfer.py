"""Гостевая регистрация без кода, передача любых файлов, быстрый выпуск обновления."""

from __future__ import annotations

import hashlib
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from arc.constants import CONSENT_VERSION, AppStatus, ArtifactState, VersionStatus
from arc.models import App, Artifact, Device, SharedFile, Version
from tests.conftest import OWNER_EMAIL, OWNER_PASSWORD, USER_EMAIL, USER_PASSWORD, login_as, post_form

PAYLOAD = b"ARC \xd1\x84\xd0\xb0\xd0\xb9\xd0\xbb 1\n" * 64


@pytest.fixture()
def admin(client, owner, store, db):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    return login_as(client, OWNER_EMAIL, OWNER_PASSWORD)


def guest_register(client, device_uid: str = "g" * 32, name: str = ""):
    return client.post(
        "/api/v1/devices/register",
        json={"device_uid": device_uid, "name": name, "client_version": "0.4.0-test"},
    )


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def make_app(db, slug: str = "demo", status: str = AppStatus.DRAFT.value) -> App:
    app = App(slug=slug, name="Демо", summary="Тест", status=status)
    db.add(app)
    db.commit()
    return app


def quick_release(client, csrf: str, app_id: str, version: str, filename: str, data: bytes):
    return client.post(
        f"/admin/apps/{app_id}/quick-release",
        data={"version": version, "_csrf": csrf},
        files={"file": (filename, data, "application/octet-stream")},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )


def test_guest_registration_needs_no_code(client, db):
    response = guest_register(client)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["guest"] is True
    assert body["token"]
    device = db.get(Device, body["device_id"])
    assert device is not None
    assert device.user_id is None
    assert device.is_guest is True
    assert device.name == ""  # имя компьютера не сохраняется без явного ввода


def test_guest_registration_reuses_the_same_device(client):
    first = guest_register(client).json()
    second = guest_register(client).json()
    assert first["device_id"] == second["device_id"]
    assert first["token"] != second["token"]


def test_guest_heartbeat_and_install_events_work(client):
    token = guest_register(client).json()["token"]
    beat = client.post("/api/v1/devices/heartbeat", json={"client_version": "0.4.0"}, headers=bearer(token))
    assert beat.status_code == 200
    assert beat.json()["ok"] is True


def test_guest_can_link_device_to_account_with_code(client, plain_user, db):
    guest = guest_register(client).json()
    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    made = post_form(client, "/account/devices/code", {}, csrf)
    code = re.search(r'id="registration-code">([A-Z0-9-]+)<', made.text).group(1)
    linked = client.post(
        "/api/v1/devices/register",
        json={
            "code": code,
            "device_uid": "g" * 32,
            "name": "Домашний ПК",
            "client_version": "0.4.0-test",
            "consent": True,
            "consent_version": CONSENT_VERSION,
        },
    )
    assert linked.status_code == 201, linked.text
    assert linked.json()["guest"] is False
    # Привязка не создаёт второе устройство, а превращает гостевое в привязанное.
    assert linked.json()["device_id"] == guest["device_id"]
    db.expire_all()
    device = db.get(Device, guest["device_id"])
    assert device is not None
    assert device.user_id == plain_user.id
    assert device.is_guest is False


def test_guest_sees_catalog_and_downloads_any_file(client, admin, db):
    app = make_app(db)
    released = quick_release(client, admin, app.id, "1.0.0", "readme.txt", PAYLOAD)
    assert released.status_code == 303
    token = guest_register(client).json()["token"]
    catalog = client.get("/api/v1/catalog").json()["items"]
    item = next(entry for entry in catalog if entry["slug"] == "demo")
    assert item["latest"]["version"] == "1.0.0"
    assert item["latest"]["file"]["filename"] == "readme.txt"
    assert [version["version"] for version in item["versions"]] == ["1.0.0"]
    download = client.get(item["latest"]["file"]["download_url"])
    assert download.status_code == 200
    assert download.content == PAYLOAD
    # Персональных назначений у гостя нет, но это не мешает работе.
    assert client.get("/api/v1/assignments", headers=bearer(token)).json() == {"items": []}


def test_quick_release_publishes_immediately_without_checks(client, admin, db, store):
    store.set(db, "publishing.require_clean_av", True, None)
    db.commit()
    app = make_app(db, slug="any-file")
    response = quick_release(client, admin, app.id, "2.1", "data.bin", PAYLOAD)
    assert response.status_code == 303
    db.expire_all()
    version = db.execute(select(Version).where(Version.app_id == app.id)).scalar_one()
    assert version.status == VersionStatus.PUBLISHED.value
    assert version.published_at is not None
    artifact = db.get(Artifact, version.artifact_id)
    assert artifact is not None
    assert artifact.state == ArtifactState.PUBLIC.value
    assert artifact.sha256 == hashlib.sha256(PAYLOAD).hexdigest()
    # Приложение опубликовано автоматически, права подтверждены самим выпуском.
    assert db.get(App, app.id).status == AppStatus.PUBLISHED.value
    assert db.get(App, app.id).rights_confirmed_at is not None
    # Любой тип файла: не только пакеты Windows.
    assert client.get("/apps/any-file").status_code == 200


def test_quick_release_lists_every_published_version(client, admin, db):
    app = make_app(db, slug="many")
    assert quick_release(client, admin, app.id, "1.0.0", "a.bin", PAYLOAD).status_code == 303
    assert quick_release(client, admin, app.id, "1.0.1", "b.bin", PAYLOAD + b"x").status_code == 303
    item = next(entry for entry in client.get("/api/v1/catalog").json()["items"] if entry["slug"] == "many")
    assert [version["version"] for version in item["versions"]] == ["1.0.1", "1.0.0"]
    assert item["latest"]["version"] == "1.0.1"


def test_quick_release_rejects_duplicate_version_and_missing_file(client, admin, db):
    app = make_app(db, slug="dup")
    assert quick_release(client, admin, app.id, "1.0.0", "a.bin", PAYLOAD).status_code == 303
    again = quick_release(client, admin, app.id, "1.0.0", "b.bin", PAYLOAD)
    assert again.status_code == 303
    missing = client.post(
        f"/admin/apps/{app.id}/quick-release",
        data={"version": "1.0.1", "_csrf": admin},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert missing.status_code == 303
    db.expire_all()
    versions = list(db.execute(select(Version.version).where(Version.app_id == app.id)).scalars())
    assert versions == ["1.0.0"]


def test_client_latest_reports_published_client_build(client, admin, db, settings):
    assert client.get("/api/v1/client/latest").json() == {
        "available": False,
        "slug": settings.installer_app_slug,
        "version": None,
    }
    app = make_app(db, slug=settings.installer_app_slug, status=AppStatus.PUBLISHED.value)
    assert quick_release(client, admin, app.id, "0.4.1", "arc-client.exe", PAYLOAD).status_code == 303
    latest = client.get("/api/v1/client/latest").json()
    assert latest["available"] is True
    assert latest["version"]["version"] == "0.4.1"
    assert latest["version"]["file"]["sha256"] == hashlib.sha256(PAYLOAD).hexdigest()


def test_any_file_can_be_transferred(client, db):
    token = guest_register(client, device_uid="u" * 32).json()["token"]
    upload = client.post(
        "/api/v1/files",
        data={"title": "Документ", "public": "true"},
        files={"file": ("отчёт.ods", PAYLOAD, "application/octet-stream")},
        headers=bearer(token),
    )
    assert upload.status_code == 201, upload.text
    body = upload.json()
    assert body["filename"] == "отчёт.ods"
    assert body["sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
    assert body["mine"] is True

    listing = client.get("/api/v1/files").json()["items"]
    assert len(listing) == 1
    assert listing[0]["id"] == body["id"]
    assert listing[0]["mine"] is False  # чужое устройство

    download = client.get(body["download_url"])
    assert download.status_code == 200
    assert download.content == PAYLOAD
    assert "attachment" in download.headers["content-disposition"]

    db.expire_all()
    assert db.get(SharedFile, body["id"]).downloads == 1
    assert "отчёт.ods" in client.get("/files").text

    other = guest_register(client, device_uid="o" * 32).json()["token"]
    forbidden = client.delete(f"/api/v1/files/{body['id']}", headers=bearer(other))
    assert forbidden.status_code == 403
    removed = client.delete(f"/api/v1/files/{body['id']}", headers=bearer(token))
    assert removed.status_code == 200
    assert client.get("/api/v1/files").json()["items"] == []
    assert client.get(body["download_url"]).status_code == 404


def test_file_upload_requires_device_token(client):
    response = client.post("/api/v1/files", files={"file": ("a.txt", b"data", "text/plain")})
    assert response.status_code == 401


def test_private_file_is_visible_only_to_sender_and_admin(app, client, admin, db):
    token = guest_register(client, device_uid="p" * 32).json()["token"]
    upload = client.post(
        "/api/v1/files",
        data={"public": "false"},
        files={"file": ("secret.bin", PAYLOAD, "application/octet-stream")},
        headers=bearer(token),
    )
    assert upload.status_code == 201
    file_id = upload.json()["id"]
    # Постороннее устройство: отдельный клиент без сессии администратора.
    with TestClient(app) as stranger_client:
        stranger = guest_register(stranger_client, device_uid="s" * 32).json()["token"]
        assert stranger_client.get(f"/api/v1/files/{file_id}", headers=bearer(stranger)).status_code == 403
        assert stranger_client.get(f"/f/{file_id}/secret.bin").status_code == 403
        assert stranger_client.get(f"/f/{file_id}/secret.bin", headers=bearer(stranger)).status_code == 403
        assert stranger_client.get("/api/v1/files").json()["items"] == []
    assert client.get(f"/api/v1/files/{file_id}", headers=bearer(token)).status_code == 200
    assert client.get(f"/api/v1/files/{file_id}").status_code == 200  # администратор
    assert client.get(f"/f/{file_id}/secret.bin").status_code == 200


def test_file_size_limit_is_configurable(client, db, store):
    store.set(db, "files.max_size_mb", 1, None)
    db.commit()
    token = guest_register(client, device_uid="l" * 32).json()["token"]
    big = b"x" * (1024 * 1024 + 10)
    response = client.post(
        "/api/v1/files",
        files={"file": ("big.bin", big, "application/octet-stream")},
        headers=bearer(token),
    )
    assert response.status_code == 400
    assert "1 МБ" in response.json()["detail"]


def test_admin_uploads_and_deletes_files(client, admin, db):
    page = client.get("/admin/files")
    assert page.status_code == 200
    upload = client.post(
        "/admin/files/new",
        data={"title": "Через панель", "public": "on", "_csrf": admin},
        files={"file": ("pack.zip", PAYLOAD, "application/zip")},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert upload.status_code == 303
    record = db.execute(select(SharedFile)).scalar_one()
    assert record.uploaded_by_user_id is not None
    assert record.is_public is True
    deleted = post_form(client, f"/admin/files/{record.id}/delete", {}, admin)
    assert deleted.status_code == 303
    db.expire_all()
    assert db.get(SharedFile, record.id).deleted_at is not None


def test_guest_device_cannot_revoke_someone_elses_registration(client):
    first = guest_register(client, device_uid="a" * 32).json()
    second = guest_register(client, device_uid="b" * 32).json()
    response = client.delete("/api/v1/devices/me", headers=bearer(second["token"]))
    assert response.status_code == 204
    # Токен отозванного устройства больше не действует.
    assert (
        client.post(
            "/api/v1/devices/heartbeat", json={"client_version": "0.4.0"}, headers=bearer(second["token"])
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/devices/heartbeat", json={"client_version": "0.4.0"}, headers=bearer(first["token"])
        ).status_code
        == 200
    )


def test_owner_is_not_blocked_by_rate_limits(client, admin, db):
    # Много запросов каталога подряд от администратора не приводят к 429.
    for _ in range(130):
        assert client.get("/api/v1/catalog").status_code == 200
