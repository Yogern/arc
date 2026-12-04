"""Публичный каталог: главная, список, карточка приложения, загрузки, /i, /privacy."""

from __future__ import annotations

import math
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from arc.catalog import (
    download_url,
    find_downloadable_artifact,
    find_public_asset,
    get_public_app,
    get_redirect,
    list_public_apps,
    media_url,
    published_versions,
    screenshots,
)
from arc.config import Settings
from arc.constants import (
    ARCHITECTURES,
    DEVICE_COLLECTED_FIELDS,
    PRIVACY_NOTICE_VERSION,
    WINDOWS_VERSIONS,
    AppStatus,
    ArtifactState,
    DistributionRights,
    VersionStatus,
)
from arc.deps import Auth, get_auth, get_db, get_settings, get_storage, get_store
from arc.downloads import serve_file
from arc.models import App, DownloadEvent, Favorite, Version, utcnow
from arc.netutil import client_ip
from arc.ratelimit import hit
from arc.settings_store import SettingsStore, list_categories
from arc.storage import Storage
from arc.templating import render

router = APIRouter(include_in_schema=False)


def _favorite_ids(db: OrmSession, auth: Auth) -> set[str]:
    if not auth.user:
        return set()
    return {row[0] for row in db.execute(select(Favorite.app_id).where(Favorite.user_id == auth.user.id))}


def _page_link(path: str, params: dict[str, str], page: int) -> str:
    query = {key: value for key, value in params.items() if value}
    query["page"] = str(page)
    return f"{path}?{urlencode(query)}"


@router.get("/", response_class=HTMLResponse)
def home(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    page_size = int(store.get(db, "catalog.page_size"))
    items, total = list_public_apps(db, sort="new", page=1, page_size=min(6, page_size))
    return render(
        request,
        "public/home.html",
        {
            "items": items,
            "total": total,
            "categories": list_categories(store, db),
            "favorites": _favorite_ids(db, auth),
            "media_url": lambda asset: media_url(asset, settings),
        },
        auth=auth,
        db=db,
    )


@router.get("/apps", response_class=HTMLResponse)
def catalog(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
    q: str = Query("", max_length=120),
    category: str = Query("", max_length=80),
    arch: str = Query("", max_length=20),
    windows: str = Query("", max_length=40),
    sort: str = Query("", max_length=20),
    page: int = Query(1, ge=1, le=10_000),
) -> HTMLResponse:
    if sort not in {"new", "updated", "name"}:
        sort = str(store.get(db, "catalog.default_sort"))
    page_size = int(store.get(db, "catalog.page_size"))
    items, total = list_public_apps(
        db, q=q, category=category, arch=arch, windows=windows, sort=sort, page=page, page_size=page_size
    )
    params = {"q": q, "category": category, "arch": arch, "windows": windows, "sort": sort}
    pages = max(1, math.ceil(total / page_size)) if total else 1
    return render(
        request,
        "public/catalog.html",
        {
            "items": items,
            "total": total,
            "page": page,
            "pages": pages,
            "filters": params,
            "categories": list_categories(store, db),
            "architectures": ARCHITECTURES,
            "windows_versions": WINDOWS_VERSIONS,
            "favorites": _favorite_ids(db, auth),
            "has_filters": any(params[key] for key in ("q", "category", "arch", "windows")),
            "page_link": lambda target: _page_link("/apps", params, target),
            "media_url": lambda asset: media_url(asset, settings),
        },
        auth=auth,
        db=db,
    )


@router.get("/apps/{slug}", response_class=HTMLResponse)
def app_detail(
    slug: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> Response:
    app = get_public_app(db, slug)
    if app is None:
        redirect = get_redirect(db, slug)
        if redirect is not None:
            target = db.get(App, redirect.app_id)
            if target is not None and target.status == AppStatus.PUBLISHED.value:
                return RedirectResponse(f"/apps/{target.slug}", status_code=301)
        raise HTTPException(status_code=404)
    versions = published_versions(db, app.id)
    latest = versions[0] if versions else None
    assets = screenshots(db, app.id)
    return render(
        request,
        "public/app_detail.html",
        {
            "app": app,
            "latest": latest,
            "versions": versions,
            "screenshots": assets,
            "media_url": lambda asset: media_url(asset, settings),
            "download_url": lambda artifact: download_url(artifact, settings),
            "is_favorite": app.id in _favorite_ids(db, auth),
            "official_only": app.distribution_rights == DistributionRights.OFFICIAL_ONLY.value,
        },
        auth=auth,
        db=db,
    )


@router.get("/apps/{slug}/download")
def download_latest(
    slug: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[Auth, Depends(get_auth)],
    version: str = Query("", max_length=40),
) -> Response:
    """Явное действие пользователя: редирект на постоянный адрес выбранной версии."""
    app = get_public_app(db, slug)
    if app is None:
        raise HTTPException(status_code=404)
    selected: Version | None = None
    if version:
        candidate = db.get(Version, version)
        if (
            candidate is not None
            and candidate.app_id == app.id
            and candidate.status == VersionStatus.PUBLISHED.value
        ):
            selected = candidate
    else:
        versions = published_versions(db, app.id)
        selected = versions[0] if versions else None
    if selected is None or selected.artifact is None:
        raise HTTPException(status_code=404)

    limit = hit(db, f"download:ip:{client_ip(request, settings)}", 120, 60)
    if not limit.allowed:
        raise HTTPException(status_code=429, detail="Слишком много загрузок. Повторите через минуту.")
    if auth.user is not None:
        db.add(DownloadEvent(user_id=auth.user.id, version_id=selected.id, created_at=utcnow()))
    db.commit()
    return RedirectResponse(download_url(selected.artifact, settings), status_code=302)


@router.api_route("/d/{sha256}/{filename}", methods=["GET", "HEAD"])
def download_artifact(
    sha256: str,
    filename: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    """Постоянный адрес опубликованного файла: потоковая отдача с Range и ETag."""
    artifact = find_downloadable_artifact(db, sha256)
    if (
        artifact is None
        or artifact.state != ArtifactState.PUBLIC.value
        or not storage.exists(artifact.storage_key)
    ):
        return Response(
            "Файл не найден или снят с публикации",
            status_code=404,
            media_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )
    return serve_file(
        request,
        storage.path(artifact.storage_key),
        settings=settings,
        filename=artifact.filename,
        content_type=artifact.content_type or "application/octet-stream",
        etag=artifact.sha256,
        cache_seconds=settings.download_cache_seconds,
        storage_key=artifact.storage_key,
    )


@router.api_route("/media/{sha256}/{filename}", methods=["GET", "HEAD"])
def media_asset(
    sha256: str,
    filename: str,
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    asset = find_public_asset(db, sha256)
    if asset is None or not storage.exists(asset.storage_key):
        return Response("Изображение не найдено", status_code=404, media_type="text/plain; charset=utf-8")
    return serve_file(
        request,
        storage.path(asset.storage_key),
        settings=settings,
        filename=asset.filename,
        content_type=asset.mime,
        etag=asset.sha256,
        cache_seconds=max(settings.download_cache_seconds, 86400),
        inline=True,
        storage_key=asset.storage_key,
    )


@router.get("/i", response_class=HTMLResponse)
def installer_shortcut(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> Response:
    """Короткий адрес установщика ARC: редирект на последнюю опубликованную версию."""
    app = db.execute(select(App).where(App.slug == settings.installer_app_slug)).scalar_one_or_none()
    version: Version | None = None
    if app is not None and app.status == AppStatus.PUBLISHED.value:
        version = db.execute(
            select(Version)
            .where(Version.app_id == app.id, Version.status == VersionStatus.PUBLISHED.value)
            .order_by(Version.published_at.desc(), Version.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
    if (
        version is not None
        and version.artifact is not None
        and version.artifact.state == ArtifactState.PUBLIC.value
    ):
        return RedirectResponse(download_url(version.artifact, settings), status_code=302)
    return render(
        request,
        "public/installer_unavailable.html",
        {"installer_slug": settings.installer_app_slug, "app": app},
        status_code=404,
        auth=auth,
        db=db,
    )


@router.get("/privacy", response_class=HTMLResponse)
def privacy(
    request: Request,
    db: Annotated[OrmSession, Depends(get_db)],
    store: Annotated[SettingsStore, Depends(get_store)],
    auth: Annotated[Auth, Depends(get_auth)],
) -> HTMLResponse:
    return render(
        request,
        "public/privacy.html",
        {
            "notice_version": PRIVACY_NOTICE_VERSION,
            "device_fields": DEVICE_COLLECTED_FIELDS,
            "ip_retention_days": store.get(db, "privacy.ip_retention_days"),
            "audit_retention_days": store.get(db, "privacy.audit_retention_days"),
            "heartbeat_interval": store.get(db, "devices.heartbeat_interval_seconds"),
        },
        auth=auth,
        db=db,
    )


@router.get("/robots.txt")
def robots() -> PlainTextResponse:
    return PlainTextResponse("User-agent: *\nDisallow: /admin\nDisallow: /account\nDisallow: /api\n")
