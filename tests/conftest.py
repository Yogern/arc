"""Общие фикстуры тестов ARC."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session as OrmSession

from arc import audit_ddl
from arc.app import create_app
from arc.config import Settings
from arc.constants import Role
from arc.db import build_session_factory
from arc.models import Base, User
from arc.security import hash_password
from arc.settings_store import SettingsStore

OWNER_EMAIL = "owner@example.org"
OWNER_PASSWORD = "Owner-Password-2026!"
USER_EMAIL = "user@example.org"
USER_PASSWORD = "User-Password-2026!"
VIEWER_EMAIL = "viewer@example.org"
VIEWER_PASSWORD = "Viewer-Password-2026!"


# ARC_TEST_DATABASE_URL=postgresql+psycopg://... — прогон всего набора на PostgreSQL.
TEST_DATABASE_URL = os.environ.get("ARC_TEST_DATABASE_URL", "")
if TEST_DATABASE_URL and not TEST_DATABASE_URL.startswith("sqlite"):
    from sqlalchemy.engine import make_url

    _db_name = make_url(TEST_DATABASE_URL).database or ""
    if "test" not in _db_name.lower():
        raise RuntimeError(
            "ARC_TEST_DATABASE_URL указывает на базу, в имени которой нет слова 'test'. "
            "Тесты удаляют и пересоздают схему — используйте отдельную тестовую базу."
        )


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    storage = tmp_path / "storage"
    storage.mkdir()
    return Settings(
        arc_env="test",
        app_base_url="http://testserver",
        database_url=TEST_DATABASE_URL or f"sqlite:///{tmp_path / 'arc.db'}",
        storage_dir=storage,
        storage_quota_mb=64,
        max_upload_mb=8,
        secret_key="test-secret-key-" + "x" * 32,
        app_encryption_key=Fernet.generate_key().decode(),
        backup_encryption_key=Fernet.generate_key().decode(),
        session_cookie_secure="false",
        download_cache_seconds=3600,
    ).finalize()


@pytest.fixture()
def app(settings: Settings):
    application = create_app(settings)
    if not settings.is_sqlite:
        Base.metadata.drop_all(application.state.engine)  # каждый тест получает чистую схему
    Base.metadata.create_all(application.state.engine)
    yield application
    application.state.engine.dispose()


@pytest.fixture()
def db(app) -> Iterator[OrmSession]:
    factory = build_session_factory(app.state.engine)
    session = factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def store(app) -> SettingsStore:
    return app.state.settings_store


@pytest.fixture()
def owner(db: OrmSession) -> User:
    user = User(
        email=OWNER_EMAIL,
        display_name="Владелец",
        password_hash=hash_password(OWNER_PASSWORD),
        role=Role.OWNER.value,
        is_active=True,
    )
    db.add(user)
    db.commit()
    return user


@pytest.fixture()
def plain_user(db: OrmSession) -> User:
    user = User(
        email=USER_EMAIL,
        display_name="Пользователь",
        password_hash=hash_password(USER_PASSWORD),
        role=Role.USER.value,
        is_active=True,
    )
    db.add(user)
    db.commit()
    return user


@pytest.fixture()
def viewer(db: OrmSession) -> User:
    user = User(
        email=VIEWER_EMAIL,
        display_name="Наблюдатель",
        password_hash=hash_password(VIEWER_PASSWORD),
        role=Role.VIEWER.value,
        is_active=True,
    )
    db.add(user)
    db.commit()
    return user


@pytest.fixture()
def client(app) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def login(client: TestClient, email: str, password: str):
    page = client.get("/login")
    assert page.status_code == 200
    csrf = _csrf_from_html(page.text)
    assert csrf, "анонимная форма входа должна содержать CSRF-токен"
    return client.post(
        "/login",
        data={"email": email, "password": password, "_csrf": csrf},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )


def logout(client: TestClient) -> None:
    page = client.get("/account")
    csrf = _csrf_from_html(page.text)
    client.post("/logout", data={"_csrf": csrf}, headers={"Origin": "http://testserver"})


@contextmanager
def unprotected_audit(db: OrmSession) -> Iterator[None]:
    """Временно снимает запрет на UPDATE журнала — только для проверки цепочки хешей."""
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        db.execute(text("DROP TRIGGER audit_logs_no_update"))
        try:
            yield
        finally:
            db.execute(text(audit_ddl.SQLITE_STATEMENTS[0]))
    else:
        db.execute(text("ALTER TABLE audit_logs DISABLE TRIGGER audit_logs_no_update"))
        try:
            yield
        finally:
            db.execute(text("ALTER TABLE audit_logs ENABLE TRIGGER audit_logs_no_update"))


def _csrf_from_html(html: str) -> str:
    marker = 'name="_csrf" value="'
    index = html.find(marker)
    if index < 0:
        return ""
    start = index + len(marker)
    return html[start : html.index('"', start)]


def csrf_token(client: TestClient, path: str = "/account") -> str:
    return _csrf_from_html(client.get(path).text)


def post_form(client: TestClient, url: str, data: dict, csrf: str, **kwargs):
    payload = dict(data)
    payload["_csrf"] = csrf
    return client.post(
        url, data=payload, headers={"Origin": "http://testserver"}, follow_redirects=False, **kwargs
    )


def login_as(client: TestClient, email: str, password: str) -> str:
    response = login(client, email, password)
    assert response.status_code == 303, response.text[:300]
    return csrf_token(client)


os.environ.setdefault("ARC_ENV", "test")
