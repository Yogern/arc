"""Каталог: создание, загрузка, проверка, публикация, скачивание, slug, поиск."""

from __future__ import annotations

import hashlib
import io
import re
import zipfile

import pytest
from sqlalchemy import select

from arc.constants import AppStatus, ArtifactState, VersionStatus
from arc.models import App, Artifact, Version
from tests.conftest import OWNER_EMAIL, OWNER_PASSWORD, login_as, post_form
from tests.signed_pe import build_pe, make_certificate, sign_pe


@pytest.fixture()
def signed_exe() -> bytes:
    cert, key = make_certificate()
    return sign_pe(build_pe(b"ARC test payload" * 40), cert, key)


@pytest.fixture()
def admin(client, owner, store, db):
    store.set(db, "security.require_mfa_for_admins", False, None)
    db.commit()
    return login_as(client, OWNER_EMAIL, OWNER_PASSWORD)


def upload_inspect(client, csrf, filename: str, content: bytes):
    return client.post(
        "/admin/apps/inspect",
        data={"_csrf": csrf},
        files={"file": (filename, io.BytesIO(content), "application/octet-stream")},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )


def create_app(client, csrf, artifact_id: str, *, name="Тестовое приложение", version="1.0.0", slug=""):
    data = {
        "name": name,
        "slug": slug,
        "summary": "Краткое описание",
        "description": "Полное описание",
        "category": "Утилиты",
        "publisher": "ARC Tests",
        "license": "MIT",
        "website_url": "https://example.org/",
        "architectures": ["x64"],
        "supported_windows": ["Windows 11", "Windows 10"],
        "distribution_rights": "own",
        "rights_note": "Тестовая лицензия",
        "rights_confirm": "on",
        "artifact_id": artifact_id,
        "version": version,
        "changelog": "Первый выпуск",
    }
    return post_form(client, "/admin/apps/new", data, csrf)


def test_public_catalog_empty_state(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "Каталог пока пуст" in page.text
    listing = client.get("/apps")
    assert listing.status_code == 200
    assert "Каталог пока пуст" in listing.text


def test_upload_inspect_publish_download(admin, client, signed_exe, db):
    response = upload_inspect(client, admin, "arc-test-setup.exe", signed_exe)
    assert response.status_code == 303
    artifact_id = response.headers["location"].split("artifact=")[1]
    artifact = db.get(Artifact, artifact_id)
    assert artifact is not None
    assert artifact.state == ArtifactState.QUARANTINE.value
    assert artifact.sha256 == hashlib.sha256(signed_exe).hexdigest()
    assert artifact.size == len(signed_exe)
    assert artifact.signature["present"] is True
    assert artifact.signature["verified"] is True
    assert artifact.av_status == "not_configured"

    response = create_app(client, admin, artifact_id)
    assert response.status_code == 303
    app_url = response.headers["location"]
    app_id = app_url.rsplit("/", 1)[1]
    app = db.get(App, app_id)
    assert app is not None and app.status == AppStatus.DRAFT.value
    version = db.execute(select(Version).where(Version.app_id == app_id)).scalar_one()
    assert version.status == VersionStatus.PENDING_REVIEW.value

    # До публикации приложение не видно посетителям.
    assert "Тестовое приложение" not in client.get("/apps").text
    assert client.get(f"/apps/{app.slug}").status_code == 404

    # Публикация версии без настроенного антивируса требует явного подтверждения.
    csrf = admin
    refused = post_form(client, f"/admin/versions/{version.id}/publish", {}, csrf)
    assert refused.status_code == 303
    db.expire_all()
    assert db.get(Version, version.id).status == VersionStatus.PENDING_REVIEW.value

    accepted = post_form(client, f"/admin/versions/{version.id}/publish", {"ack_no_av": "on"}, csrf)
    assert accepted.status_code == 303
    db.expire_all()
    assert db.get(Version, version.id).status == VersionStatus.PUBLISHED.value
    assert db.get(Artifact, artifact_id).state == ArtifactState.PUBLIC.value

    published = post_form(client, f"/admin/apps/{app_id}/status", {"action": "publish"}, csrf)
    assert published.status_code == 303
    db.expire_all()
    assert db.get(App, app_id).status == AppStatus.PUBLISHED.value

    listing = client.get("/apps")
    assert "Тестовое приложение" in listing.text
    detail = client.get(f"/apps/{app.slug}")
    assert detail.status_code == 200
    assert artifact.sha256 in detail.text
    assert "Подпись проверена" in detail.text
    assert "не доказывают, что программа безопасна" in detail.text

    redirect = client.get(f"/apps/{app.slug}/download?version={version.id}", follow_redirects=False)
    assert redirect.status_code == 302
    stable_url = redirect.headers["location"]
    assert stable_url == f"/d/{artifact.sha256}/arc-test-setup.exe"

    download = client.get(stable_url)
    assert download.status_code == 200
    assert download.content == signed_exe
    assert download.headers["etag"] == f'"{artifact.sha256}"'
    assert download.headers["content-length"] == str(len(signed_exe))
    assert download.headers["accept-ranges"] == "bytes"
    assert "immutable" in download.headers["cache-control"]
    assert download.headers["content-disposition"].startswith("attachment;")

    partial = client.get(stable_url, headers={"Range": "bytes=10-19"})
    assert partial.status_code == 206
    assert partial.content == signed_exe[10:20]
    assert partial.headers["content-range"] == f"bytes 10-19/{len(signed_exe)}"
    assert partial.headers["content-length"] == "10"

    tail = client.get(stable_url, headers={"Range": "bytes=-16"})
    assert tail.status_code == 206
    assert tail.content == signed_exe[-16:]

    invalid = client.get(stable_url, headers={"Range": f"bytes={len(signed_exe) + 5}-"})
    assert invalid.status_code == 416

    head = client.head(stable_url)
    assert head.status_code == 200
    assert head.content == b""

    conditional = client.get(stable_url, headers={"If-None-Match": f'"{artifact.sha256}"'})
    assert conditional.status_code == 200  # тело отдаётся всегда; кеширование решает браузер

    # Снятие версии с публикации закрывает файл, но история остаётся.
    unpublish = post_form(client, f"/admin/versions/{version.id}/unpublish", {}, csrf)
    assert unpublish.status_code == 303
    assert client.get(stable_url).status_code == 404
    db.expire_all()
    assert db.get(Version, version.id).status == VersionStatus.UNPUBLISHED.value


def test_private_pages_are_not_cached(admin, client):
    for path in ("/account", "/admin", "/admin/apps"):
        response = client.get(path)
        assert response.headers["cache-control"] == "no-store"


def test_slug_change_keeps_old_address(admin, client, signed_exe, db):
    response = upload_inspect(client, admin, "slug-app.exe", signed_exe)
    artifact_id = response.headers["location"].split("artifact=")[1]
    created = create_app(client, admin, artifact_id, name="Приложение", slug="first-slug")
    app_id = created.headers["location"].rsplit("/", 1)[1]
    version = db.execute(select(Version).where(Version.app_id == app_id)).scalar_one()
    post_form(client, f"/admin/versions/{version.id}/publish", {"ack_no_av": "on"}, admin)
    post_form(client, f"/admin/apps/{app_id}/status", {"action": "publish"}, admin)
    assert client.get("/apps/first-slug").status_code == 200

    page = client.get(f"/admin/apps/{app_id}")
    csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    changed = post_form(
        client,
        f"/admin/apps/{app_id}/edit",
        {
            "name": "Приложение",
            "slug": "second-slug",
            "summary": "",
            "description": "",
            "category": "Утилиты",
            "publisher": "",
            "license": "",
            "website_url": "",
        },
        csrf,
    )
    assert changed.status_code == 303

    redirect = client.get("/apps/first-slug", follow_redirects=False)
    assert redirect.status_code == 301
    assert redirect.headers["location"] == "/apps/second-slug"


@pytest.mark.parametrize(
    "slug",
    ["Admin", "two words", "-bad", "bad-", "админ", "admin", "a" * 70, "x/y"],
)
def test_invalid_slugs_rejected(admin, client, signed_exe, slug):
    response = upload_inspect(client, admin, "slug.exe", signed_exe)
    artifact_id = response.headers["location"].split("artifact=")[1]
    created = create_app(client, admin, artifact_id, slug=slug)
    assert created.status_code == 303
    assert created.headers["location"] == "/admin/apps/new"


def test_duplicate_slug_rejected(admin, client, signed_exe, db):
    response = upload_inspect(client, admin, "dup.exe", signed_exe)
    artifact_id = response.headers["location"].split("artifact=")[1]
    assert create_app(client, admin, artifact_id, slug="same-slug").headers["location"] != "/admin/apps/new"
    response = upload_inspect(
        client, admin, "dup2.exe", sign_pe(build_pe(b"other payload"), *make_certificate())
    )
    artifact2 = response.headers["location"].split("artifact=")[1]
    second = create_app(client, admin, artifact2, slug="same-slug")
    assert second.headers["location"] == "/admin/apps/new"
    assert db.execute(select(App).where(App.slug == "same-slug")).scalars().all().__len__() == 1


def test_rights_confirmation_required(admin, client, signed_exe):
    response = upload_inspect(client, admin, "rights.exe", signed_exe)
    artifact_id = response.headers["location"].split("artifact=")[1]
    created = post_form(
        client,
        "/admin/apps/new",
        {
            "name": "Без прав",
            "category": "Утилиты",
            "distribution_rights": "own",
            "artifact_id": artifact_id,
            "version": "1.0",
        },
        admin,
    )
    assert created.headers["location"] == "/admin/apps/new"
    page = client.get("/admin/apps/new")
    assert "право распространения" in page.text


def test_search_and_filters(admin, client, signed_exe, db):
    for index, name in enumerate(["Альфа", "Бета"]):
        response = upload_inspect(
            client,
            admin,
            f"app{index}.exe",
            sign_pe(build_pe(f"payload {index}".encode()), *make_certificate()),
        )
        artifact_id = response.headers["location"].split("artifact=")[1]
        created = create_app(client, admin, artifact_id, name=name, slug=f"app-{index}")
        app_id = created.headers["location"].rsplit("/", 1)[1]
        version = db.execute(select(Version).where(Version.app_id == app_id)).scalar_one()
        post_form(client, f"/admin/versions/{version.id}/publish", {"ack_no_av": "on"}, admin)
        post_form(client, f"/admin/apps/{app_id}/status", {"action": "publish"}, admin)

    assert "Альфа" in client.get("/apps?q=Альфа").text
    assert "Бета" not in client.get("/apps?q=Альфа").text
    assert "Ничего не найдено" in client.get("/apps?q=несуществующее").text
    assert "Альфа" in client.get("/apps?category=Утилиты").text
    assert "Альфа" not in client.get("/apps?category=Офис").text


def test_xss_in_description_is_escaped(admin, client, signed_exe):
    response = upload_inspect(client, admin, "xss.exe", signed_exe)
    artifact_id = response.headers["location"].split("artifact=")[1]
    data = {
        "name": "<script>alert(1)</script>",
        "summary": "<img src=x onerror=alert(2)>",
        "description": "<b>жирный</b>\n<script>alert(3)</script>",
        "category": "Утилиты",
        "distribution_rights": "own",
        "rights_note": "ok",
        "rights_confirm": "on",
        "artifact_id": artifact_id,
        "version": "1.0",
    }
    created = post_form(client, "/admin/apps/new", data, admin)
    app_id = created.headers["location"].rsplit("/", 1)[1]
    version_id = re.search(
        r'href="/admin/versions/([0-9a-f]{32})"', client.get(f"/admin/apps/{app_id}").text
    ).group(1)
    post_form(client, f"/admin/versions/{version_id}/publish", {"ack_no_av": "on"}, admin)
    post_form(client, f"/admin/apps/{app_id}/status", {"action": "publish"}, admin)

    admin_page = client.get(f"/admin/apps/{app_id}").text
    slug = re.search(r'id="slug" type="text" name="slug" value="([^"]+)"', admin_page).group(1)
    detail = client.get(f"/apps/{slug}")
    assert detail.status_code == 200
    assert "<script>alert(1)</script>" not in detail.text
    assert "<script>alert(3)</script>" not in detail.text
    assert "&lt;script&gt;" in detail.text
    assert "<img src=x onerror" not in detail.text


def test_upload_rejects_wrong_type_and_content(admin, client):
    text_file = upload_inspect(client, admin, "notes.txt", b"hello")
    assert text_file.headers["location"] == "/admin/apps/new"
    page = client.get("/admin/apps/new")
    assert "Недопустимый формат файла" in page.text

    fake_exe = upload_inspect(client, admin, "fake.exe", b"PK\x03\x04" + b"\x00" * 200)
    assert fake_exe.headers["location"] == "/admin/apps/new"
    assert (
        "не соответствует" in client.get("/admin/apps/new").text.lower()
        or "формат" in client.get("/admin/apps/new").text.lower()
    )

    corrupt = upload_inspect(client, admin, "broken.zip", b"PK\x03\x04" + b"\x00" * 50)
    assert corrupt.headers["location"] == "/admin/apps/new"


def test_upload_rejects_unsafe_archive(admin, client):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("../../evil.txt", "x")
    response = upload_inspect(client, admin, "evil.zip", buffer.getvalue())
    assert response.headers["location"] == "/admin/apps/new"
    page = client.get("/admin/apps/new")
    assert "небезопасн" in page.text.lower() or "путь" in page.text.lower()


def test_upload_rejects_zip_bomb(admin, client):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("big.bin", b"\x00" * (6 * 1024 * 1024))
    response = upload_inspect(client, admin, "bomb.zip", buffer.getvalue())
    assert response.headers["location"] == "/admin/apps/new"
    page = client.get("/admin/apps/new")
    assert "сжат" in page.text.lower() or "распаков" in page.text.lower()


def test_upload_over_limit_rejected(admin, client, settings):
    store = client.app.state.settings_store
    with client.app.state.session_factory() as session:
        store.set(session, "uploads.max_size_mb", 1, None)
        session.commit()
    payload = b"MZ" + b"\x00" * (1024 * 1024 + 4096)
    response = upload_inspect(client, admin, "huge.exe", payload)
    assert response.headers["location"] == "/admin/apps/new"
    assert "лимит" in client.get("/admin/apps/new").text.lower()


def test_path_traversal_filename_is_neutralized(admin, client, signed_exe, db):
    response = upload_inspect(client, admin, "../../../etc/passwd.exe", signed_exe)
    assert response.status_code == 303
    artifact_id = response.headers["location"].split("artifact=")[1]
    artifact = db.get(Artifact, artifact_id)
    assert "/" not in artifact.filename and ".." not in artifact.filename
    storage_root = client.app.state.storage.root.resolve()
    assert (storage_root / artifact.storage_key).resolve().is_relative_to(storage_root)


def test_duplicate_upload_is_deduplicated(admin, client, signed_exe, db):
    first = upload_inspect(client, admin, "same.exe", signed_exe)
    second = upload_inspect(client, admin, "copy.exe", signed_exe)
    assert first.headers["location"] == second.headers["location"]
    count = (
        db.execute(select(Artifact).where(Artifact.sha256 == hashlib.sha256(signed_exe).hexdigest()))
        .scalars()
        .all()
    )
    assert len(count) == 1


def test_unpublishing_app_closes_direct_file_url(admin, client, signed_exe, db):
    """Постоянный адрес файла перестаёт работать, как только приложение снято с публикации."""
    response = upload_inspect(client, admin, "withdraw.exe", signed_exe)
    artifact_id = response.headers["location"].split("artifact=")[1]
    created = create_app(client, admin, artifact_id, slug="withdraw-app")
    app_id = created.headers["location"].rsplit("/", 1)[1]
    version = db.execute(select(Version).where(Version.app_id == app_id)).scalar_one()
    artifact = db.get(Artifact, artifact_id)
    post_form(client, f"/admin/versions/{version.id}/publish", {"ack_no_av": "on"}, admin)
    post_form(client, f"/admin/apps/{app_id}/status", {"action": "publish"}, admin)
    stable_url = f"/d/{artifact.sha256}/withdraw.exe"
    assert client.get(stable_url).status_code == 200

    post_form(client, f"/admin/apps/{app_id}/status", {"action": "unpublish"}, admin)
    assert client.get("/apps/withdraw-app").status_code == 404
    assert client.get(stable_url).status_code == 404
    assert client.get("/apps/withdraw-app/download").status_code == 404

    # Публикация приложения обратно возвращает файл по тому же адресу.
    post_form(client, f"/admin/apps/{app_id}/status", {"action": "publish"}, admin)
    assert client.get(stable_url).status_code == 200
    assert client.get(stable_url).content == signed_exe


def test_delete_version_blocked_after_download(admin, client, signed_exe, db):
    response = upload_inspect(client, admin, "del.exe", signed_exe)
    artifact_id = response.headers["location"].split("artifact=")[1]
    created = create_app(client, admin, artifact_id, slug="del-app")
    app_id = created.headers["location"].rsplit("/", 1)[1]
    version = db.execute(select(Version).where(Version.app_id == app_id)).scalar_one()
    post_form(client, f"/admin/versions/{version.id}/publish", {"ack_no_av": "on"}, admin)
    post_form(client, f"/admin/apps/{app_id}/status", {"action": "publish"}, admin)
    client.get(f"/apps/del-app/download?version={version.id}", follow_redirects=False)

    page = client.get(f"/admin/versions/{version.id}")
    csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    refused = post_form(client, f"/admin/versions/{version.id}/delete", {"confirm": version.version}, csrf)
    assert refused.status_code == 303
    db.expire_all()
    assert db.get(Version, version.id) is not None
    assert "загрузках" in client.get(f"/admin/versions/{version.id}").text
