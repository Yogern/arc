"""Интеграции: Google Drive и CI — честное «не подключено», реальные потоки при настройке."""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import timedelta

import pytest
from sqlalchemy import select

from arc.constants import BuildStatus
from arc.integrations import ci as ci_integration
from arc.integrations import google_drive as gdrive
from arc.models import App, Artifact, BuildJob, Job, Version, utcnow
from arc.scanner import scan_file
from tests.conftest import OWNER_EMAIL, OWNER_PASSWORD, login_as, post_form
from tests.signed_pe import build_pe, make_certificate, sign_pe
from tests.test_catalog import create_app, upload_inspect


@pytest.fixture()
def admin(client, owner, store, db):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    return login_as(client, OWNER_EMAIL, OWNER_PASSWORD)


def test_google_drive_reports_not_connected(admin, client, db, settings):
    status = gdrive.status(db, settings)
    assert status.configured is False and status.connected is False

    page = client.get("/admin/integrations")
    assert "Не подключено" in page.text
    assert "GOOGLE_CLIENT_ID" in page.text
    backups = client.get("/admin/backups")
    assert "не настроен" in backups.text.lower()
    assert "не заменяет" in backups.text.lower()

    response = post_form(client, "/admin/integrations/google/connect", {}, admin)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/integrations"
    assert "GOOGLE_CLIENT_ID" in client.get("/admin/integrations").text


def test_ci_reports_not_connected_and_disables_builds(admin, client, db, settings):
    status = ci_integration.status(settings)
    assert status.configured is False
    assert ci_integration.can_request_build(settings) is False

    page = client.get("/admin/builds")
    assert "CI не подключён" in page.text
    assert "Сборка на сервере отключена" in page.text

    signed = sign_pe(build_pe(b"payload"), *make_certificate())
    artifact_id = upload_inspect(client, admin, "ci.exe", signed).headers["location"].split("artifact=")[1]
    created = create_app(client, admin, artifact_id, name="CI приложение", slug="ci-app")
    app_id = created.headers["location"].rsplit("/", 1)[1]

    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("main.py", "print('hello')\n")
    response = client.post(
        "/admin/builds/new",
        data={"_csrf": admin, "app_id": app_id, "version": "1.0.0", "result_filename": "ci-app.exe"},
        files={"source": ("src.zip", io.BytesIO(source.getvalue()), "application/zip")},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/builds"
    db.expire_all()
    assert db.execute(select(BuildJob)).scalars().all() == []
    assert "не подключена" in client.get("/admin/builds").text


def test_antivirus_not_configured_never_claims_clean(admin, client, signed_bytes, settings, tmp_path):
    from arc.constants import AvStatus

    path = tmp_path / "sample.exe"
    path.write_bytes(signed_bytes)
    result = scan_file(path, settings)
    assert result.status == AvStatus.NOT_CONFIGURED
    assert result.scanner in {"", "none"}
    assert "не настроен" in result.detail.lower() or result.detail == ""


@pytest.fixture()
def signed_bytes() -> bytes:
    return sign_pe(build_pe(b"payload"), *make_certificate())


def test_ci_webhook_signature_and_payload(settings, db, owner, sample_app):
    build = BuildJob(
        app_id=sample_app.id, version="1.0", result_filename="sig-app.exe", requested_by=owner.id
    )
    db.add(build)
    db.flush()
    source_token, callback_token = ci_integration.issue_tokens(db, build)
    payload = ci_integration.build_webhook_payload(
        settings, build, sample_app, "src.zip", "a" * 64, 10, source_token, callback_token
    )
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    signature = ci_integration.sign_payload(body, "secret")
    assert ci_integration.verify_signature(body, signature, "secret")
    assert not ci_integration.verify_signature(body + b"x", signature, "secret")
    assert not ci_integration.verify_signature(body, "wrong", "secret")
    assert payload["source"]["url"].endswith(f"/api/ci/builds/{build.id}/source")
    assert payload["callback"]["complete_url"].endswith(f"/api/ci/builds/{build.id}/complete")
    assert source_token not in (build.source_token_hash or "")
    assert callback_token not in (build.callback_token_hash or "")


def test_ci_callback_tokens_and_source_download(admin, client, db, owner, sample_app):
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("main.py", "print('hello')\n")
    uploaded = client.post(
        "/admin/apps/inspect",
        data={"_csrf": admin},
        files={"file": ("src.zip", io.BytesIO(source.getvalue()), "application/zip")},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303

    # Переводим загруженный архив в исходники сборки напрямую через модель (загрузка исходников доступна только при настроенном CI).
    artifact = db.execute(select(Artifact).where(Artifact.filename == "src.zip")).scalar_one()
    artifact.kind = "source"
    artifact.state = "private"
    build = BuildJob(
        app_id=sample_app.id,
        version="2.0.0",
        status=BuildStatus.BUILDING.value,
        source_artifact_id=artifact.id,
        result_filename="app.exe",
        requested_by=owner.id,
    )
    db.add(build)
    db.flush()
    source_token, callback_token = ci_integration.issue_tokens(db, build)
    db.commit()

    assert client.get(f"/api/ci/builds/{build.id}/source").status_code == 403
    assert (
        client.get(f"/api/ci/builds/{build.id}/source", headers={"X-ARC-Source-Token": "wrong"}).status_code
        == 403
    )
    ok = client.get(f"/api/ci/builds/{build.id}/source", headers={"X-ARC-Source-Token": source_token})
    assert ok.status_code == 200
    assert ok.content == source.getvalue()

    failed = client.post(
        f"/api/ci/builds/{build.id}/complete",
        json={
            "status": "failed",
            "message": "компиляция не удалась",
            "log_tail": "error: x\nsecret-token=abc",
        },
        headers={"X-ARC-Callback-Token": "wrong"},
    )
    assert failed.status_code == 403

    done = client.post(
        f"/api/ci/builds/{build.id}/complete",
        json={
            "status": "failed",
            "message": "компиляция не удалась",
            "log_tail": "error: x\nsecret-token=abc",
        },
        headers={"X-ARC-Callback-Token": callback_token},
    )
    assert done.status_code == 200
    db.expire_all()
    updated = db.get(BuildJob, build.id)
    assert updated.status == BuildStatus.FAILED.value
    assert updated.callback_token_hash is None and updated.source_token_hash is None
    cleanup = db.execute(select(Job).where(Job.kind == "cleanup_source")).scalars().all()
    assert len(cleanup) == 1


def test_ci_callback_token_expires(db, owner, sample_app):
    build = BuildJob(
        app_id=sample_app.id,
        version="3.1",
        status=BuildStatus.BUILDING.value,
        result_filename="x.exe",
        requested_by=owner.id,
    )
    db.add(build)
    db.flush()
    _source_token, callback_token = ci_integration.issue_tokens(db, build)
    db.flush()
    assert ci_integration.check_callback_token(build, callback_token) is True
    build.started_at = utcnow() - ci_integration.CALLBACK_TOKEN_TTL - timedelta(minutes=1)
    db.flush()
    assert ci_integration.check_callback_token(build, callback_token) is False


def test_stale_builds_fail_without_builder_answer(db, owner, sample_app, monkeypatch):
    from arc import worker as worker_module

    build = BuildJob(
        app_id=sample_app.id,
        version="3.2",
        status=BuildStatus.BUILDING.value,
        result_filename="x.exe",
        requested_by=owner.id,
    )
    source = Artifact(
        sha256="b" * 64,
        size=10,
        filename="src.zip",
        kind="source",
        state="private",
        storage_key="sources/src.zip",
    )
    db.add(source)
    db.flush()
    build.started_at = utcnow() - timedelta(hours=7)
    build.source_artifact_id = source.id
    fresh = BuildJob(
        app_id=sample_app.id,
        version="3.3",
        status=BuildStatus.BUILDING.value,
        result_filename="y.exe",
        requested_by=owner.id,
    )
    fresh.started_at = utcnow() - timedelta(minutes=5)
    db.add_all([build, fresh])
    db.flush()
    ci_integration.issue_tokens(db, build)
    enqueued: list[str] = []
    monkeypatch.setattr(worker_module, "enqueue", lambda _db, kind, payload: enqueued.append(kind))
    stale = worker_module.stale_builds(db, utcnow(), 6)
    db.flush()
    assert [row.id for row in stale] == [build.id]
    assert build.status == BuildStatus.FAILED.value
    assert build.finished_at is not None
    assert "не ответил" in build.ci_message
    assert build.callback_token_hash is None and build.source_token_hash is None
    assert fresh.status == BuildStatus.BUILDING.value
    assert enqueued == ["cleanup_source"]


def test_ci_source_token_expires(db, owner, sample_app):
    build = BuildJob(app_id=sample_app.id, version="3.0", result_filename="x.exe", requested_by=owner.id)
    db.add(build)
    db.flush()
    source_token, _callback = ci_integration.issue_tokens(db, build)
    build.source_token_expires_at = utcnow() - timedelta(minutes=1)
    db.flush()
    assert ci_integration.check_source_token(build, source_token) is False


@pytest.fixture()
def sample_app(db, owner) -> App:
    row = App(
        slug="fixture-app",
        name="Fixture",
        category="Утилиты",
        created_by=owner.id,
        distribution_rights="own",
        rights_confirmed_at=utcnow(),
    )
    db.add(row)
    db.commit()
    return row


def test_build_result_requires_callback_token(admin, client, db, owner, sample_app, signed_bytes):
    build = BuildJob(
        app_id=sample_app.id,
        version="4.0",
        status=BuildStatus.BUILDING.value,
        result_filename="fixture.exe",
        requested_by=owner.id,
    )
    db.add(build)
    db.flush()
    _source_token, callback_token = ci_integration.issue_tokens(db, build)
    db.commit()

    response = client.post(
        f"/api/ci/builds/{build.id}/artifact",
        data={},
        files={"file": ("fixture.exe", io.BytesIO(signed_bytes), "application/octet-stream")},
        headers={"X-ARC-Callback-Token": callback_token},
    )
    assert response.status_code == 201
    payload = response.json()
    assert payload["sha256"]

    done = client.post(
        f"/api/ci/builds/{build.id}/complete",
        json={"status": "success"},
        headers={"X-ARC-Callback-Token": callback_token},
    )
    assert done.status_code == 200
    db.expire_all()
    build = db.get(BuildJob, build.id)
    assert build.status == BuildStatus.PENDING_REVIEW.value
    assert build.result_artifact.state == "quarantine"
    assert build.result_artifact.sha256 == payload["sha256"]
    version = db.execute(select(Version).where(Version.app_id == sample_app.id)).scalars().all()
    assert version == []  # автопубликация выключена по умолчанию


def test_no_auto_publish_without_signature_and_av(admin, client, db, owner, sample_app, store):
    from arc.constants import JobKind

    store.set(db, "publishing.auto_publish_ci", True, owner)
    db.commit()
    build = BuildJob(
        app_id=sample_app.id,
        version="5.0",
        status=BuildStatus.BUILDING.value,
        result_filename="fixture.exe",
        requested_by=owner.id,
        auto_publish=True,
    )
    db.add(build)
    db.flush()
    _source_token, callback_token = ci_integration.issue_tokens(db, build)
    db.commit()

    unsigned = build_pe(b"unsigned payload")
    client.post(
        f"/api/ci/builds/{build.id}/artifact",
        data={},
        files={"file": ("fixture.exe", io.BytesIO(unsigned), "application/octet-stream")},
        headers={"X-ARC-Callback-Token": callback_token},
    )
    client.post(
        f"/api/ci/builds/{build.id}/complete",
        json={"status": "success"},
        headers={"X-ARC-Callback-Token": callback_token},
    )
    db.expire_all()
    build = db.get(BuildJob, build.id)
    assert build.status == BuildStatus.PENDING_REVIEW.value
    assert "подпись" in build.ci_message.lower()
    assert db.execute(select(Version).where(Version.app_id == sample_app.id)).scalars().all() == []
    _ = JobKind
    _ = re
