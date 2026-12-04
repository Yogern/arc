"""Эксплуатация: миграции, CLI первого владельца, аудит, настройки, ошибки и безопасность ответов."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from arc import audit as audit_service
from arc import cli
from arc.app import create_app
from arc.config import Settings, SettingsError
from arc.constants import Role
from arc.models import AuditLog, AuditMaintenance, Base, DataDeletionRequest, Setting, User, utcnow
from arc.security import verify_password
from tests.conftest import (
    OWNER_EMAIL,
    OWNER_PASSWORD,
    TEST_DATABASE_URL,
    USER_EMAIL,
    USER_PASSWORD,
    login_as,
    post_form,
    unprotected_audit,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def admin(client, owner, store, db):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    return login_as(client, OWNER_EMAIL, OWNER_PASSWORD)


# --- Миграции ---


def _alembic(args: list[str], db_url: str, storage: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "ARC_ENV": "test",
            "ARC_ENV_FILE": str(storage.parent / "no-such.env"),
            "DATABASE_URL": db_url,
            "STORAGE_DIR": str(storage),
            "APP_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "SECRET_KEY": "migration-test-secret-" + "x" * 32,
        }
    )
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _check_migrations(db_url: str, storage: Path, *, sqlite_path: Path | None = None) -> None:
    up = _alembic(["upgrade", "head"], db_url, storage)
    assert up.returncode == 0, up.stderr

    from arc.db import build_engine

    engine = build_engine(Settings(database_url=db_url).finalize())
    try:
        inspector = inspect(engine)
        names = set(inspector.get_table_names())
        assert set(Base.metadata.tables) <= names
        assert names - set(Base.metadata.tables) == {"alembic_version"}
        for name, table in Base.metadata.tables.items():
            actual = {column["name"] for column in inspector.get_columns(name)}
            expected = {column.name for column in table.columns}
            assert actual == expected, name
        if engine.dialect.name == "sqlite":
            with sqlite3.connect(sqlite_path) as conn:
                triggers = {
                    row[0] for row in conn.execute("select name from sqlite_master where type='trigger'")
                }
        else:
            with engine.connect() as conn:
                triggers = set(
                    conn.execute(text("select tgname from pg_trigger where not tgisinternal")).scalars()
                )
        assert {"audit_logs_no_update", "audit_logs_no_delete"} <= triggers
    finally:
        engine.dispose()

    check = _alembic(["check"], db_url, storage)
    assert check.returncode == 0, check.stdout + check.stderr
    assert "No new upgrade operations detected" in check.stdout + check.stderr

    down = _alembic(["downgrade", "base"], db_url, storage)
    assert down.returncode == 0, down.stderr
    if sqlite_path is not None:
        with sqlite3.connect(sqlite_path) as conn:
            left = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
    else:
        engine = build_engine(Settings(database_url=db_url).finalize())
        try:
            with engine.connect() as conn:
                left = set(
                    conn.execute(text("select tablename from pg_tables where schemaname='public'")).scalars()
                )
                functions = (
                    conn.execute(text("select proname from pg_proc where proname like 'arc_audit%'"))
                    .scalars()
                    .all()
                )
            assert functions == []
        finally:
            engine.dispose()
    assert left == {"alembic_version"}

    again = _alembic(["upgrade", "head"], db_url, storage)
    assert again.returncode == 0, again.stderr


def test_migrations_on_sqlite(tmp_path: Path):
    db_path = tmp_path / "migrated.db"
    storage = tmp_path / "storage"
    storage.mkdir()
    _check_migrations(f"sqlite:///{db_path}", storage, sqlite_path=db_path)


@pytest.mark.skipif(
    not TEST_DATABASE_URL.startswith("postgresql"),
    reason="задайте ARC_TEST_DATABASE_URL=postgresql+psycopg://... для проверки на PostgreSQL",
)
def test_migrations_on_postgresql(tmp_path: Path):
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    storage = tmp_path / "storage"
    storage.mkdir()
    name = "arc_mig_" + uuid.uuid4().hex[:12]
    admin = create_engine(make_url(TEST_DATABASE_URL).set(database="postgres"), isolation_level="AUTOCOMMIT")
    base, _, query = TEST_DATABASE_URL.partition("?")
    db_url = base.rsplit("/", 1)[0] + "/" + name + (f"?{query}" if query else "")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            _check_migrations(db_url, storage)
        finally:
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        admin.dispose()


# --- CLI ---


def _cli_env(monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path) -> None:
    monkeypatch.setenv("ARC_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("ARC_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.setenv("STORAGE_DIR", str(settings.storage_dir))
    monkeypatch.setenv("APP_ENCRYPTION_KEY", settings.app_encryption_key)
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", settings.backup_encryption_key)
    monkeypatch.setenv("SECRET_KEY", settings.secret_key)
    monkeypatch.setenv("APP_BASE_URL", settings.app_base_url)


def test_cli_creates_first_owner_once(app, settings, monkeypatch, capsys, tmp_path):
    _cli_env(monkeypatch, settings, tmp_path)
    monkeypatch.setenv("ARC_OWNER_PASSWORD", "First-Admin-Password-2026!")

    assert cli.main(["create-owner", "--email", "cli-owner@example.org", "--display-name", "CLI"]) == 0
    assert "cli-owner@example.org" in capsys.readouterr().out

    with app.state.session_factory() as db:
        user = db.execute(select(User).where(User.email == "cli-owner@example.org")).scalar_one()
        assert user.role == Role.OWNER.value
        assert verify_password(user.password_hash, "First-Admin-Password-2026!")
        assert db.execute(select(AuditLog).where(AuditLog.action == "user.owner_created")).scalars().all()

    assert cli.main(["create-owner", "--email", "second@example.org"]) == 1
    assert "Владелец уже создан" in capsys.readouterr().err
    assert cli.main(["create-owner", "--email", "not-an-email"]) == 2

    monkeypatch.setenv("ARC_OWNER_PASSWORD", "short")
    assert cli.main(["create-owner", "--email", "third@example.org"]) == 1  # владелец уже есть


def test_cli_rejects_weak_owner_password(app, settings, monkeypatch, capsys, tmp_path):
    _cli_env(monkeypatch, settings, tmp_path)
    monkeypatch.setenv("ARC_OWNER_PASSWORD", "12345")
    assert cli.main(["create-owner", "--email", "weak@example.org"]) == 2
    assert "Пароль не подходит" in capsys.readouterr().err
    with app.state.session_factory() as db:
        assert db.execute(select(User).where(User.email == "weak@example.org")).scalar_one_or_none() is None


def test_cli_verify_audit_detects_tampering(app, settings, monkeypatch, capsys, tmp_path):
    _cli_env(monkeypatch, settings, tmp_path)
    with app.state.session_factory() as db:
        audit_service.record(db, action="test.one", entity_type="test", entity_id="1")
        audit_service.record(db, action="test.two", entity_type="test", entity_id="2")
        db.commit()

    assert cli.main(["verify-audit"]) == 0
    assert "не нарушена" in capsys.readouterr().out

    with app.state.session_factory() as db:
        entry = db.execute(select(AuditLog).order_by(AuditLog.seq.asc())).scalars().first()
        with unprotected_audit(db):
            entry.details = {"changed": "задним числом"}
            db.commit()

    assert cli.main(["verify-audit"]) == 1
    assert "Нарушена" in capsys.readouterr().out


def test_cli_prune_audit_keeps_chain(app, settings, monkeypatch, capsys, tmp_path):
    _cli_env(monkeypatch, settings, tmp_path)
    old = utcnow() - timedelta(days=400)
    with app.state.session_factory() as db:
        prev = audit_service.GENESIS
        for index in range(2):
            created = old + timedelta(minutes=index)
            entry = AuditLog(
                action=f"test.old.{index}",
                entity_type="test",
                entity_id=str(index),
                details={},
                created_at=created,
                prev_hash=prev,
                entry_hash=AuditLog.compute_hash(
                    prev, created, None, f"test.old.{index}", "test", str(index), {}
                ),
            )
            db.add(entry)
            db.flush()
            prev = entry.entry_hash
        audit_service.record(db, action="test.fresh", entity_type="test", entity_id="3")
        db.commit()

    assert cli.main(["prune-audit", "--days", "365"]) == 2
    assert "--yes" in capsys.readouterr().err
    assert cli.main(["prune-audit", "--days", "10", "--yes"]) == 2
    assert "30 дней" in capsys.readouterr().err

    assert cli.main(["prune-audit", "--days", "365", "--yes"]) == 0
    assert "Удалено записей: 2" in capsys.readouterr().out
    with app.state.session_factory() as db:
        ok, checked, _message = audit_service.verify_chain(db)
        assert ok is True
        assert checked == 2
        anchor = db.get(Setting, audit_service.ANCHOR_KEY)
        assert anchor is not None and anchor.value["seq"] == 2


def test_cli_check_config_reports_integrations(app, settings, monkeypatch, capsys, tmp_path):
    _cli_env(monkeypatch, settings, tmp_path)
    assert cli.main(["check-config"]) == 0
    out = capsys.readouterr().out
    assert "Конфигурация корректна." in out
    assert "Антивирус:        не подключён" in out
    assert "Сборка CI:        не подключена" in out
    assert "Google Drive:     не настроен" in out
    assert "Шифрование копий: да" in out


def test_cli_check_config_without_schema(monkeypatch, capsys, tmp_path):
    """На пустой базе команда объясняет, что делать, а не падает с traceback."""
    monkeypatch.setenv("ARC_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("ARC_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'empty.db'}")
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("APP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SECRET_KEY", "check-config-test-secret-" + "x" * 32)
    assert cli.main(["check-config"]) == 1
    err = capsys.readouterr().err
    assert "alembic upgrade head" in err
    assert "Traceback" not in err


# --- Аудит ---


def test_audit_chain_and_sanitization(db, owner):
    audit_service.record(
        db,
        action="test.secrets",
        actor=owner,
        entity_type="user",
        entity_id=owner.id,
        details={"password": "plain", "api_token": "t", "client_secret": "s", "filename": "x" * 900},
    )
    audit_service.record(db, action="test.second", actor=owner, entity_type="user", entity_id=owner.id)
    db.commit()

    ok, checked, _message = audit_service.verify_chain(db)
    assert ok is True and checked == 2

    entry = db.execute(select(AuditLog).where(AuditLog.action == "test.secrets")).scalar_one()
    assert entry.details["password"] == "[скрыто]"
    assert entry.details["api_token"] == "[скрыто]"
    assert entry.details["client_secret"] == "[скрыто]"
    assert entry.details["filename"].endswith("…") and len(entry.details["filename"]) == 501
    assert entry.actor_email == owner.email

    second = db.execute(select(AuditLog).where(AuditLog.action == "test.second")).scalar_one()
    assert second.prev_hash == entry.entry_hash

    with unprotected_audit(db):
        entry.details = {"filename": "подмена"}
        db.commit()
    ok, _checked, message = audit_service.verify_chain(db)
    assert ok is False and "Нарушена" in message


def test_audit_is_append_only_in_database(db, owner):
    """Журнал защищён триггерами: UPDATE и DELETE запрещены на уровне БД."""
    audit_service.record(
        db, action="test.immutable", actor=owner, entity_type="user", entity_id=owner.id, ip="203.0.113.5"
    )
    db.commit()
    entry = db.execute(select(AuditLog).where(AuditLog.action == "test.immutable")).scalar_one()
    seq = entry.seq

    for statement in (
        "update audit_logs set action = 'hacked' where seq = :seq",
        "update audit_logs set ip = '198.51.100.1' where seq = :seq",
        "update audit_logs set details = '{}' where seq = :seq",
        "update audit_logs set entry_hash = 'x' where seq = :seq",
        "delete from audit_logs where seq = :seq",
    ):
        with pytest.raises(Exception):  # noqa: B017 - тип ошибки зависит от драйвера
            db.execute(text(statement), {"seq": seq})
        db.rollback()
    db.expire_all()
    assert db.get(AuditLog, seq).action == "test.immutable"

    # Обезличивание IP — единственное разрешённое изменение записи.
    db.execute(text("update audit_logs set ip = null where seq = :seq"), {"seq": seq})
    db.commit()
    db.expire_all()
    assert db.get(AuditLog, seq).ip is None

    # Удаление — только в режиме служебных операций (очистка по сроку хранения).
    with pytest.raises(Exception):  # noqa: B017
        db.execute(text("delete from audit_logs where seq = :seq"), {"seq": seq})
    db.rollback()
    with audit_service.maintenance(db):
        db.execute(text("delete from audit_logs where seq = :seq"), {"seq": seq})
    db.commit()
    db.expire_all()
    assert db.get(AuditLog, seq) is None
    assert db.execute(select(AuditMaintenance)).scalars().all() == []


# --- Настройки ---


def _settings_form(store, db) -> dict[str, str]:
    form: dict[str, str] = {}
    for key, defn in store.definitions.items():
        value = store.get(db, key)
        if defn.kind == "bool":
            if value:
                form[key] = "on"
        elif defn.kind == "int" or defn.kind == "choice":
            form[key] = str(value)
        else:
            form[key] = "\n".join(value) if defn.kind == "categories" else ", ".join(value)
    return form


def test_settings_page_renders_every_definition(admin, client, store, db):
    page = client.get("/admin/settings")
    assert page.status_code == 200
    for key, defn in store.definitions.items():
        field_id = "setting-" + key.replace(".", "-")
        assert f'name="{key}"' in page.text, key
        assert f'id="{field_id}"' in page.text, key
        if defn.kind == "int":
            assert f'min="{defn.minimum}"' in page.text
            assert f'max="{defn.maximum}"' in page.text
        if defn.kind == "choice":
            for code, _label in defn.choices:
                assert f'value="{code}"' in page.text
    assert len(store.definitions) == 19


def test_settings_save_persists_and_validates(admin, client, store, db):
    form = _settings_form(store, db)
    form["privacy.ip_retention_days"] = "45"
    form["backups.retention_count"] = "7"
    form["notifications.email_enabled"] = "on"
    response = post_form(client, "/admin/settings", form, admin)
    assert response.status_code == 303
    db.expire_all()
    store.invalidate()
    assert store.get(db, "privacy.ip_retention_days") == 45
    assert store.get(db, "backups.retention_count") == 7
    assert store.get(db, "notifications.email_enabled") is True
    entry = db.execute(select(AuditLog).where(AuditLog.action == "settings.changed")).scalars().all()
    assert entry and "privacy.ip_retention_days" in entry[-1].details["keys"]

    bad = _settings_form(store, db)
    bad["privacy.ip_retention_days"] = "99999"
    bad["backups.retention_count"] = "3"
    response = post_form(client, "/admin/settings", bad, admin)
    assert response.status_code == 303
    assert "Максимальное значение" in client.get("/admin/settings").text
    db.expire_all()
    store.invalidate()
    assert store.get(db, "privacy.ip_retention_days") == 45
    assert store.get(db, "backups.retention_count") == 7


def test_settings_ignore_unknown_keys_and_reject_bad_choices(admin, client, store, db):
    form = _settings_form(store, db)
    form["catalog.categories"] = "Игры\nОфис"
    form["security.registration_mode"] = "open"
    form["security.session_ttl_hours"] = "not-a-number"
    response = post_form(client, "/admin/settings", form, admin)
    assert response.status_code == 303
    db.expire_all()
    store.invalidate()
    # Ни одно значение не применяется, если есть ошибка.
    assert store.get(db, "security.registration_mode") != "open"
    assert store.get(db, "security.session_ttl_hours") == 12
    assert store.get(db, "catalog.categories") != ["Игры", "Офис"]

    good = _settings_form(store, db)
    good["catalog.categories"] = "Игры\nОфис"
    good["security.registration_mode"] = "open"
    good["security.session_ttl_hours"] = "8"
    post_form(client, "/admin/settings", good, admin)
    db.expire_all()
    store.invalidate()
    assert store.get(db, "catalog.categories") == ["Игры", "Офис"]
    assert store.get(db, "security.registration_mode") == "open"
    assert store.get(db, "security.session_ttl_hours") == 8


def test_settings_store_rejects_unknown_key(store, db):
    with pytest.raises(KeyError):
        store.set(db, "security.there_is_no_such_setting", True, None)


# --- Ошибки и заголовки ---


def test_security_headers_and_cache_policy(client):
    page = client.get("/")
    assert page.status_code == 200
    headers = page.headers
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "script-src 'self'" in headers["Content-Security-Policy"]
    assert headers["Cache-Control"] == "no-store"

    static = client.get("/static/css/arc.css")
    assert static.status_code == 200
    assert static.headers["Cache-Control"] == "public, max-age=31536000, immutable"


def test_not_found_pages_are_generic(client):
    html = client.get("/no-such-page")
    assert html.status_code == 404
    assert "Такой страницы нет" in html.text
    assert "Traceback" not in html.text

    api = client.get("/api/v1/no-such-endpoint", headers={"Accept": "application/json"})
    assert api.status_code == 404
    assert api.json()["detail"]


def test_unhandled_error_does_not_leak_details(app):
    @app.get("/__boom")
    def boom():  # type: ignore[no-untyped-def]
        raise RuntimeError("internal-secret-detail")

    with TestClient(app, raise_server_exceptions=False) as local:
        response = local.get("/__boom")
    assert response.status_code == 500
    assert "internal-secret-detail" not in response.text
    assert "Traceback" not in response.text
    assert "Произошла ошибка на сервере" in response.text


def test_body_limit_rejects_large_requests(client, settings):
    oversized = settings.max_upload_bytes + 2 * 1024 * 1024 + 1
    response = client.post(
        "/login",
        content=b"x" * oversized,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 413
    assert "лимит" in response.text.lower()


def test_docs_are_disabled_in_production(tmp_path: Path):
    production = Settings(
        arc_env="production",
        app_base_url="https://arc.example.org",
        database_url=f"sqlite:///{tmp_path / 'prod.db'}",
        allow_sqlite_in_production=True,
        storage_dir=tmp_path / "storage",
        secret_key="production-secret-" + "x" * 32,
        app_encryption_key=Fernet.generate_key().decode(),
        session_cookie_secure="true",
    ).finalize()
    application = create_app(production)
    Base.metadata.create_all(application.state.engine)
    try:
        with TestClient(application) as local:
            assert local.get("/docs").status_code == 404
            assert local.get("/openapi.json").status_code == 404
            assert local.get("/").status_code == 200
    finally:
        application.state.engine.dispose()


def test_production_guards(tmp_path: Path):
    common = {
        "arc_env": "production",
        "app_base_url": "https://arc.example.org",
        "database_url": f"sqlite:///{tmp_path / 'guard.db'}",
        "storage_dir": tmp_path / "storage",
        "secret_key": "production-secret-" + "x" * 32,
        "app_encryption_key": Fernet.generate_key().decode(),
    }
    with pytest.raises(SettingsError):
        Settings(**common).finalize()  # SQLite без явного разрешения
    with pytest.raises(SettingsError):
        Settings(
            **{**common, "allow_sqlite_in_production": True, "app_base_url": "http://arc.example.org"}
        ).finalize()
    with pytest.raises(SettingsError):
        Settings(**{**common, "allow_sqlite_in_production": True, "secret_key": "short"}).finalize()


# --- Личный кабинет ---


ADMIN_PAGES = {
    "/admin": "Сводка",
    "/admin/apps": "Приложения",
    "/admin/apps/new": "Новое приложение",
    "/admin/builds": "Сборки",
    "/admin/assignments": "Назначения",
    "/admin/users": "Пользователи",
    "/admin/groups": "Группы",
    "/admin/devices": "Зарегистрированные устройства",
    "/admin/deletion-requests": "Запросы на удаление данных",
    "/admin/audit": "Журнал аудита",
    "/admin/backups": "Резервные копии",
    "/admin/settings": "Настройки",
    "/admin/integrations": "Интеграции",
    "/admin/jobs": "Очередь задач",
}


def test_admin_pages_render_with_headings(admin, client):
    for path, heading in ADMIN_PAGES.items():
        page = client.get(path)
        assert page.status_code == 200, path
        assert f"<h1>{heading}" in page.text, path
        assert "Traceback" not in page.text
        assert 'name="_csrf"' in page.text or path in {"/admin/audit"}


def test_admin_detail_pages_render(admin, client, db, owner):
    from arc.models import App, Artifact, BuildJob, Version

    app_row = App(
        slug="detail-app",
        name="Детальное",
        category="Утилиты",
        created_by=owner.id,
        distribution_rights="own",
        rights_confirmed_at=utcnow(),
    )
    db.add(app_row)
    db.flush()
    artifact = Artifact(
        sha256="c" * 64,
        size=10,
        filename="detail.exe",
        kind="package",
        state="quarantine",
        storage_key=f"quarantine/{app_row.id}.bin",
        source="upload",
        uploaded_by=owner.id,
    )
    db.add(artifact)
    db.flush()
    version = Version(app_id=app_row.id, version="1.0.0", artifact_id=artifact.id, created_by=owner.id)
    build = BuildJob(app_id=app_row.id, version="1.1.0", result_filename="detail.exe", requested_by=owner.id)
    db.add_all([version, build])
    db.commit()

    for path, heading in (
        (f"/admin/apps/{app_row.id}", "Детальное"),
        (f"/admin/artifacts/{artifact.id}", "Файл"),
        (f"/admin/versions/{version.id}", "Версия 1.0.0"),
        (f"/admin/builds/{build.id}", "Сборка 1.1.0"),
        (f"/admin/users/{owner.id}", owner.email),
    ):
        page = client.get(path)
        assert page.status_code == 200, path
        assert heading in page.text, path


def test_account_pages_show_real_content(client, plain_user, db):
    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    overview = client.get("/account")
    assert overview.status_code == 200
    assert USER_EMAIL in overview.text
    assert "Пользователь" in overview.text

    devices = client.get("/account/devices")
    assert "не отправляет команды" in devices.text

    privacy = client.get("/account/privacy")
    assert "Выгрузить данные" in privacy.text
    for field in ("Имя устройства", "Версия клиента"):
        assert field in privacy.text

    export = client.get("/account/privacy/export")
    assert export.status_code == 200
    assert export.headers["content-disposition"].startswith("attachment;")
    payload = json.loads(export.text)
    assert payload["account"]["email"] == USER_EMAIL
    text = export.text
    for forbidden in ("password_hash", "mfa_secret", "token_hash", "csrf"):
        assert forbidden not in text
    _ = csrf


def test_account_deletion_request_and_cancel(client, plain_user, db):
    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    wrong = post_form(client, "/account/privacy/delete-request", {"confirm": "нет"}, csrf)
    assert wrong.status_code == 303
    db.expire_all()
    assert (
        db.execute(select(DataDeletionRequest).where(DataDeletionRequest.user_id == plain_user.id))
        .scalars()
        .all()
        == []
    )

    created = post_form(client, "/account/privacy/delete-request", {"confirm": "УДАЛИТЬ"}, csrf)
    assert created.status_code == 303
    assert "Запрос на удаление отправлен" in client.get("/account/privacy").text
    db.expire_all()
    pending = db.execute(
        select(DataDeletionRequest).where(DataDeletionRequest.user_id == plain_user.id)
    ).scalar_one()
    assert pending.status == "pending"

    # Повторный запрос не создаёт дубликат.
    post_form(client, "/account/privacy/delete-request", {"confirm": "УДАЛИТЬ"}, csrf)
    db.expire_all()
    assert (
        len(
            db.execute(select(DataDeletionRequest).where(DataDeletionRequest.user_id == plain_user.id))
            .scalars()
            .all()
        )
        == 1
    )

    cancelled = post_form(client, "/account/privacy/delete-cancel", {}, csrf)
    assert cancelled.status_code == 303
    db.expire_all()
    assert db.get(DataDeletionRequest, pending.id).status == "cancelled"
    assert "Запрос на удаление отправлен" not in client.get("/account/privacy").text


def test_password_change_rotates_session_and_shows_flash(client, plain_user, db):
    csrf = login_as(client, USER_EMAIL, USER_PASSWORD)
    old_cookie = client.cookies.get("arc_session")
    wrong = post_form(
        client,
        "/account/password",
        {
            "current_password": "wrong",
            "new_password": "Fresh-Passphrase-2026!",
            "new_password_confirm": "Fresh-Passphrase-2026!",
        },
        csrf,
    )
    assert wrong.status_code == 400
    assert "Текущий пароль указан неверно" in wrong.text

    changed = post_form(
        client,
        "/account/password",
        {
            "current_password": USER_PASSWORD,
            "new_password": "Fresh-Passphrase-2026!",
            "new_password_confirm": "Fresh-Passphrase-2026!",
        },
        csrf,
    )
    assert changed.status_code == 303
    assert client.cookies.get("arc_session") != old_cookie
    page = client.get("/account")
    assert "Пароль изменён." in page.text

    from tests.conftest import logout

    logout(client)
    relogin = login_as(client, USER_EMAIL, "Fresh-Passphrase-2026!")
    assert relogin
    db.expire_all()
    assert db.execute(select(AuditLog).where(AuditLog.action == "auth.password_changed")).scalars().all()
