"""Резервные копии и фоновый обработчик."""

from __future__ import annotations

import gzip
import json
from datetime import timedelta

from sqlalchemy import func, select

from arc import backup as backup_service
from arc import jobs as jobs_module
from arc.constants import ArtifactState, JobKind, JobStatus
from arc.integrations import google_drive as gdrive
from arc.jobs import enqueue, queue_stats, worker_alive
from arc.models import App, Artifact, AuditLog, AuthSession, Backup, Job, Version, utcnow
from arc.worker import Worker
from tests.conftest import OWNER_EMAIL, OWNER_PASSWORD, login_as, post_form
from tests.signed_pe import build_pe, make_certificate, sign_pe
from tests.test_catalog import create_app, upload_inspect


def make_worker(app, settings) -> Worker:
    return Worker(settings)


def drain(worker: Worker, limit: int = 20) -> int:
    processed = 0
    while processed < limit and worker.run_once():
        processed += 1
    return processed


def test_backup_roundtrip_and_integrity(app, settings, db, owner, client, store):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    csrf = login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    signed = sign_pe(build_pe(b"payload"), *make_certificate())
    artifact_id = upload_inspect(client, csrf, "backup.exe", signed).headers["location"].split("artifact=")[1]
    created = create_app(client, csrf, artifact_id, name="Резервируемое", slug="backup-app")
    app_id = created.headers["location"].rsplit("/", 1)[1]

    worker = make_worker(app, settings)
    enqueue(
        db,
        JobKind.CREATE_BACKUP.value,
        {"kind": "manual", "upload": False, "created_by": owner.id},
        created_by=owner,
    )
    db.commit()
    assert drain(worker) >= 1

    db.expire_all()
    backups = backup_service.list_backups(db)
    assert len(backups) == 1
    backup = backups[0]
    assert backup.encrypted is True
    assert backup.status == "ready"
    assert backup.gdrive_file_id == ""

    result = backup_service.verify_backup(db, backup, storage=app.state.storage, settings=settings)
    assert result.ok is True
    assert result.payload is not None
    assert result.manifest["format_version"] == backup.format_version

    blob = app.state.storage.path(backup.storage_key).read_bytes()
    assert b"backup-app" not in blob  # копия зашифрована
    assert b"password_hash" not in blob
    assert b"mfa_secret" not in blob
    assert b"refresh_token" not in blob

    preview = backup_service.preview_restore(db, result.payload, app.state.storage)
    assert preview["counts"]["apps"] == 1
    assert preview["new_apps"] == []

    # Удаляем приложение и восстанавливаем из копии.
    db.delete(db.get(App, app_id))
    db.commit()
    enqueue(
        db,
        JobKind.RESTORE_BACKUP.value,
        {"backup_id": backup.id, "actor_id": owner.id},
        created_by=owner,
        max_attempts=1,
    )
    db.commit()
    assert drain(worker) >= 1

    db.expire_all()
    restored = db.execute(select(App).where(App.slug == "backup-app")).scalar_one()
    assert restored.name == "Резервируемое"
    versions = db.execute(select(Version).where(Version.app_id == restored.id)).scalars().all()
    assert len(versions) == 1 and versions[0].artifact is not None
    safety = db.execute(select(Backup).where(Backup.kind == "pre_restore")).scalars().all()
    assert len(safety) == 1


def test_backup_excludes_secrets_and_binaries(app, settings, db, owner):
    backup = backup_service.create_backup(
        db, storage=app.state.storage, settings=settings, store=app.state.settings_store, created_by=owner.id
    )
    result = backup_service.verify_backup(db, backup, storage=app.state.storage, settings=settings)
    assert result.ok and result.payload is not None
    text = json.dumps(result.payload, ensure_ascii=False)
    for forbidden in (
        "password_hash",
        "mfa_secret",
        "token_hash",
        "csrf_token",
        "refresh_token",
        "secrets_enc",
    ):
        assert forbidden not in text
    users = result.payload.get("users", [])
    assert users and users[0]["email"] == owner.email
    assert set(users[0]) == {
        "id",
        "email",
        "role",
        "is_active",
        "display_name",
        "created_at",
        "last_login_at",
    }
    assert "artifacts" in result.payload
    for artifact in result.payload["artifacts"]:
        assert "storage_key" in artifact and "sha256" in artifact

    # Список пользователей можно исключить.
    app.state.settings_store.set(db, "backups.include_users", False, owner)
    db.commit()
    second = backup_service.create_backup(
        db, storage=app.state.storage, settings=settings, store=app.state.settings_store
    )
    payload = backup_service.verify_backup(db, second, storage=app.state.storage, settings=settings).payload
    assert payload.get("users", []) == []


def test_tampered_backup_fails_verification(app, settings, db, owner):
    backup = backup_service.create_backup(
        db, storage=app.state.storage, settings=settings, store=app.state.settings_store
    )
    path = app.state.storage.path(backup.storage_key)
    blob = bytearray(path.read_bytes())
    blob[-1] ^= 0xFF
    path.write_bytes(bytes(blob))
    result = backup_service.verify_backup(db, backup, storage=app.state.storage, settings=settings)
    assert result.ok is False
    assert "контрольная сумма" in result.message.lower() or "не совпадает" in result.message.lower()


def test_unencrypted_backup_when_key_missing(app, settings, db, owner):
    settings.backup_encryption_key = ""
    backup = backup_service.create_backup(
        db, storage=app.state.storage, settings=settings, store=app.state.settings_store
    )
    assert backup.encrypted is False
    blob = app.state.storage.path(backup.storage_key).read_bytes()
    assert gzip.decompress(blob)[:1] == b"{"
    result = backup_service.verify_backup(db, backup, storage=app.state.storage, settings=settings)
    assert result.ok


def test_backup_upload_to_drive_uses_encrypted_bytes(app, settings, db, owner, monkeypatch):
    backup = backup_service.create_backup(
        db, storage=app.state.storage, settings=settings, store=app.state.settings_store
    )
    uploads: list[tuple[str, str, bytes]] = []

    monkeypatch.setattr(gdrive, "is_connected", lambda db, settings: True)
    monkeypatch.setattr(gdrive, "get_access_token", lambda db, settings: "token")
    monkeypatch.setattr(gdrive, "ensure_backup_folder", lambda token, at=None: ("root", "month"))

    def fake_upload(token, folder_id, filename, data, mime):
        uploads.append((folder_id, filename, data))
        return f"file-{len(uploads)}"

    monkeypatch.setattr(gdrive, "upload_file", fake_upload)
    worker = make_worker(app, settings)
    enqueue(db, JobKind.UPLOAD_BACKUP.value, {"backup_id": backup.id})
    db.commit()
    assert drain(worker) == 1

    db.expire_all()
    backup = db.get(Backup, backup.id)
    assert backup.status == "uploaded"
    assert backup.gdrive_file_id == "file-1"
    assert backup.gdrive_folder_id == "month"
    assert len(uploads) == 2
    assert uploads[0][2] == app.state.storage.path(backup.storage_key).read_bytes()
    manifest = json.loads(uploads[1][2])
    assert manifest["file_sha256"] == backup.sha256
    assert manifest["encrypted"] is True


def test_upload_skipped_when_drive_not_connected(app, settings, db, owner):
    backup = backup_service.create_backup(
        db, storage=app.state.storage, settings=settings, store=app.state.settings_store
    )
    worker = make_worker(app, settings)
    enqueue(db, JobKind.UPLOAD_BACKUP.value, {"backup_id": backup.id})
    db.commit()
    drain(worker)
    db.expire_all()
    backup = db.get(Backup, backup.id)
    assert backup.status == "ready"
    assert backup.gdrive_file_id == ""
    assert "не подключён" in backup.error


def test_worker_scan_job_without_antivirus(app, settings, db, owner, client, store):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    csrf = login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
    signed = sign_pe(build_pe(b"payload"), *make_certificate())
    artifact_id = upload_inspect(client, csrf, "scan.exe", signed).headers["location"].split("artifact=")[1]
    artifact = db.get(Artifact, artifact_id)
    assert artifact.av_status == "not_configured"

    worker = make_worker(app, settings)
    enqueue(db, JobKind.SCAN_ARTIFACT.value, {"artifact_id": artifact_id}, created_by=owner)
    db.commit()
    assert drain(worker) == 1
    db.expire_all()
    artifact = db.get(Artifact, artifact_id)
    assert artifact.av_status == "not_configured"  # не выдаём «проверено» без сканера
    job = db.execute(select(Job).where(Job.kind == JobKind.SCAN_ARTIFACT.value)).scalar_one()
    assert job.status == JobStatus.DONE.value


def test_worker_failure_is_recorded_and_retried(app, settings, db, owner):
    worker = make_worker(app, settings)
    enqueue(db, "unknown_kind", {}, created_by=owner, max_attempts=1)
    db.commit()
    assert worker.run_once() is True
    db.expire_all()
    job = db.execute(select(Job).where(Job.kind == "unknown_kind")).scalar_one()
    assert job.status == JobStatus.FAILED.value
    assert "Неизвестный тип задачи" in job.last_error
    stats = queue_stats(db)
    assert stats.get("failed", 0) == 1


def test_worker_heartbeat_and_maintenance(app, settings, db, owner):
    worker = make_worker(app, settings)
    assert worker_alive(db) is False
    worker.heartbeat()
    db.expire_all()
    assert worker_alive(db) is True

    old = utcnow() - timedelta(days=400)
    entry = AuditLog(
        actor_email=owner.email,
        action="auth.login_success",
        entity_type="user",
        entity_id=owner.id,
        details={},
        ip="203.0.113.10",
        created_at=old,
        prev_hash="0" * 64,
        entry_hash="x" * 64,
    )
    db.add(entry)
    db.add(
        AuthSession(
            id="s" * 64,
            user_id=owner.id,
            csrf_token="c" * 32,
            mfa_verified=True,
            ip="203.0.113.11",
            last_seen_at=old,
            expires_at=utcnow() + timedelta(days=1),
        )
    )
    db.commit()

    worker.maintenance()
    enqueue(db, JobKind.PRUNE_IP.value, {})
    db.commit()
    drain(worker)
    db.expire_all()
    assert db.execute(select(AuditLog).where(AuditLog.action == "auth.login_success")).scalar_one().ip is None
    assert db.execute(select(AuthSession)).scalar_one().ip is None


def test_worker_heartbeats_while_a_long_job_runs(app, settings, db, monkeypatch):
    """Панель считает worker живым по отметке: она должна обновляться и во время долгой задачи."""
    import threading
    import time

    import arc.worker as worker_module
    from arc.models import WorkerHeartbeat

    assert worker_module.HEARTBEAT_SECONDS * 3 <= jobs_module.WORKER_STALE_SECONDS
    monkeypatch.setattr(worker_module, "HEARTBEAT_SECONDS", 0.2)
    worker = make_worker(app, settings)
    worker.settings.worker_poll_seconds = 0.5
    monkeypatch.setattr(worker, "run_once", lambda: (time.sleep(1.0), False)[1])
    monkeypatch.setattr(worker, "maintenance", lambda: None)

    thread = threading.Thread(target=worker.run_forever, daemon=True)
    thread.start()
    try:
        time.sleep(0.8)  # первая «долгая задача» ещё выполняется
        db.expire_all()
        beat = db.get(WorkerHeartbeat, "default")
        assert beat is not None
        assert (utcnow() - beat.last_seen_at).total_seconds() < 0.6
        assert jobs_module.worker_alive(db) is True
    finally:
        worker._stop = True
        thread.join(timeout=5.0)
    assert thread.is_alive() is False


def test_backup_retention_prunes_oldest(app, settings, db, owner):
    worker = make_worker(app, settings)
    ids = []
    for _ in range(3):
        backup = backup_service.create_backup(
            db, storage=app.state.storage, settings=settings, store=app.state.settings_store
        )
        ids.append(backup.id)
    app.state.settings_store.set(db, "backups.retention_count", 2, owner)
    db.commit()
    enqueue(db, JobKind.PRUNE_BACKUPS.value, {})
    db.commit()
    drain(worker)
    db.expire_all()
    remaining = {row.id for row in backup_service.list_backups(db)}
    assert remaining == set(ids[1:])
    assert (
        db.execute(
            select(func.count()).select_from(Backup).where(Backup.deleted_at.is_not(None))
        ).scalar_one()
        == 1
    )


def test_cleanup_source_removes_working_copy(app, settings, db, owner):
    from arc.models import App as AppModel

    storage = app.state.storage
    artifact = Artifact(
        sha256="b" * 64,
        size=10,
        filename="src.zip",
        kind="source",
        state=ArtifactState.PRIVATE.value,
        storage_key="sources/artifact.bin",
        source="upload",
        uploaded_by=owner.id,
    )
    db.add(artifact)
    db.flush()
    artifact.storage_key = f"sources/{artifact.id}.bin"
    storage.write_bytes(artifact.storage_key, b"1234567890")
    db.commit()

    worker = make_worker(app, settings)
    enqueue(db, JobKind.CLEANUP_SOURCE.value, {"artifact_id": artifact.id})
    db.commit()
    drain(worker)
    db.expire_all()
    artifact = db.get(Artifact, artifact.id)
    assert artifact.state == ArtifactState.DELETED.value
    assert storage.exists(artifact.storage_key) is False
    _ = AppModel


def test_backup_ui_requires_worker(admin_client, client, db):
    csrf = admin_client
    response = post_form(client, "/admin/backups/new", {}, csrf)
    assert response.status_code == 303
    page = client.get("/admin/backups")
    assert "Фоновый обработчик не запущен" in page.text
    db.expire_all()
    assert db.execute(select(Job).where(Job.kind == JobKind.CREATE_BACKUP.value)).scalars().all() == []


def test_backup_ui_queues_job_when_worker_alive(admin_client, client, db, settings, app):
    Worker(settings).heartbeat()
    response = post_form(client, "/admin/backups/new", {"upload": "on"}, admin_client)
    assert response.status_code == 303
    db.expire_all()
    jobs = db.execute(select(Job).where(Job.kind == JobKind.CREATE_BACKUP.value)).scalars().all()
    assert len(jobs) == 1
    assert jobs[0].status == JobStatus.QUEUED.value


import pytest  # noqa: E402


@pytest.fixture()
def admin_client(client, owner, store, db):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    return login_as(client, OWNER_EMAIL, OWNER_PASSWORD)
