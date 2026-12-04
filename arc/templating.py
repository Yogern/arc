"""Шаблоны Jinja2: общий контекст, фильтры, вспомогательные функции."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession
from starlette.requests import Request
from starlette.responses import HTMLResponse

from arc import __version__
from arc.constants import (
    APP_STATUS_LABELS,
    ARTIFACT_STATE_LABELS,
    AV_STATUS_LABELS,
    BACKUP_STATUS_LABELS,
    BUILD_STATUS_LABELS,
    INSTALL_STATUS_LABELS,
    JOB_KIND_LABELS,
    ROLE_LABELS,
    VERSION_STATUS_LABELS,
)
from arc.deps import Auth
from arc.models import Notification, utcnow
from arc.settings_store import SettingsStore

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

DEFAULT_PREFS: dict[str, str] = {
    "theme": "system",  # system | light | dark
    "density": "comfortable",  # comfortable | compact
    "card_size": "medium",  # small | medium | large
    "sort": "new",  # new | updated | name
    "language": "ru",
}

PREF_CHOICES: dict[str, tuple[str, ...]] = {
    "theme": ("system", "light", "dark"),
    "density": ("comfortable", "compact"),
    "card_size": ("small", "medium", "large"),
    "sort": ("new", "updated", "name"),
    "language": ("ru",),
}


def format_size(value: int | float | None) -> str:
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        return "—"
    units = ("Б", "КБ", "МБ", "ГБ", "ТБ")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    if index == 0:
        return f"{int(size)} {units[index]}"
    digits = 2 if size >= 100 else 1
    return f"{size:.{digits}f}".replace(".", ",") + f" {units[index]}"


def format_dt(value: datetime | None, with_seconds: bool = False) -> str:
    if not value:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC)
    fmt = "%d.%m.%Y %H:%M:%S" if with_seconds else "%d.%m.%Y %H:%M"
    return value.strftime(fmt) + " UTC"


def format_date(value: Any) -> str:
    if not value:
        return "—"
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%d.%m.%Y")
    return value.strftime("%d.%m.%Y")


def humanize_delta(value: datetime | None, now: datetime | None = None) -> str:
    if not value:
        return "никогда"
    now = now or utcnow()
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    delta = now - value
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "только что"
    if seconds < 60:
        return "только что"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} мин. назад"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} ч. назад"
    days = hours // 24
    if days < 30:
        return f"{days} дн. назад"
    return format_date(value)


def short_hash(value: str | None, length: int = 12) -> str:
    if not value:
        return "—"
    return value[:length]


def icon(name: str, css_class: str = "") -> Markup:
    cls = ("icon " + css_class).strip()
    return Markup(
        f'<svg class="{cls}" aria-hidden="true" focusable="false">'
        f'<use href="/static/icons/lucide.svg#{name}"></use></svg>'
    )


def csrf_input(auth: Auth) -> Markup:
    return Markup(f'<input type="hidden" name="_csrf" value="{auth.csrf_token}">')


def normalize_prefs(raw: dict[str, Any] | None) -> dict[str, str]:
    prefs = dict(DEFAULT_PREFS)
    if isinstance(raw, dict):
        for key, allowed in PREF_CHOICES.items():
            value = raw.get(key)
            if isinstance(value, str) and value in allowed:
                prefs[key] = value
    return prefs


LABEL_GROUPS: dict[str, dict] = {
    "app_status": APP_STATUS_LABELS,
    "version_status": VERSION_STATUS_LABELS,
    "build_status": BUILD_STATUS_LABELS,
    "av_status": AV_STATUS_LABELS,
    "artifact_state": ARTIFACT_STATE_LABELS,
    "role": ROLE_LABELS,
    "install_status": INSTALL_STATUS_LABELS,
    "job_kind": JOB_KIND_LABELS,
    "backup_status": BACKUP_STATUS_LABELS,
}

_STATUS_KINDS = {
    "published": "ok",
    "public": "ok",
    "clean": "ok",
    "ready": "ok",
    "uploaded": "ok",
    "done": "ok",
    "success": "ok",
    "pending_review": "warn",
    "pending": "warn",
    "queued": "info",
    "building": "info",
    "running": "info",
    "creating": "info",
    "uploading": "info",
    "reviewing": "info",
    "draft": "neutral",
    "unpublished": "neutral",
    "archived": "neutral",
    "quarantine": "warn",
    "private": "neutral",
    "deleted": "neutral",
    "not_configured": "neutral",
    "failed": "danger",
    "error": "danger",
    "infected": "danger",
    "owner": "accent",
    "editor": "info",
    "viewer": "neutral",
    "user": "neutral",
}


def _plain(mapping: dict) -> dict[str, str]:
    """Ключи StrEnum → строки: в Jinja поиск идёт по обычным строкам."""
    return {str(key): value for key, value in mapping.items()}


def status_kind(value: object) -> str:
    """CSS-класс метки по значению статуса."""
    return _STATUS_KINDS.get(str(value), "neutral")


def build_templates(auto_reload: bool = True) -> Jinja2Templates:
    """Шаблоны Jinja2. ``auto_reload=False`` отключает проверку файлов при каждом рендере."""
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    env = templates.env
    env.autoescape = True
    env.auto_reload = auto_reload
    env.globals.update(
        icon=icon,
        csrf_input=csrf_input,
        asset_version=__version__,
        format_size=format_size,
        format_dt=format_dt,
        humanize_delta=humanize_delta,
        app_labels={
            "app_status": _plain(APP_STATUS_LABELS),
            "version_status": _plain(VERSION_STATUS_LABELS),
            "build_status": _plain(BUILD_STATUS_LABELS),
            "av_status": _plain(AV_STATUS_LABELS),
            "artifact_state": _plain(ARTIFACT_STATE_LABELS),
            "role": _plain(ROLE_LABELS),
            "install_status": _plain(INSTALL_STATUS_LABELS),
            "job_kind": _plain(JOB_KIND_LABELS),
            "backup_status": _plain(BACKUP_STATUS_LABELS),
        },
        label=lambda group, value: _plain(LABEL_GROUPS[group]).get(str(value), str(value)),
        status_kind=status_kind,
    )
    env.filters.update(
        filesize=format_size,
        dt=format_dt,
        date=format_date,
        ago=humanize_delta,
        short_hash=short_hash,
    )
    return templates


def add_flash(auth: Auth, message: str, kind: str = "success") -> None:
    """Добавляет сообщение в сессию. Вызывающий код должен сделать commit."""
    if auth.session is None:
        return
    flashes = list(auth.session.flash or [])
    flashes.append({"message": message[:400], "kind": kind})
    auth.session.flash = flashes[-5:]


def pop_flashes(auth: Auth, db: OrmSession) -> list[dict[str, str]]:
    if auth.session is None:
        return []
    flashes = list(auth.session.flash or [])
    if flashes:
        auth.session.flash = []
        db.commit()
    return flashes


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    auth: Auth | None = None,
    db: OrmSession | None = None,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    """Рендерит шаблон с общим контекстом (пользователь, CSRF, сообщения, настройки)."""
    return _render(request, name, context, status_code, auth, db, headers)


def _render(
    request: Request,
    name: str,
    context: dict[str, Any] | None,
    status_code: int,
    auth: Auth | None,
    db: OrmSession | None,
    headers: dict[str, str] | None,
) -> HTMLResponse:
    if auth is None:
        auth = getattr(request.state, "auth", None) or Auth()
    own_db = db is None
    if own_db:
        db = request.app.state.session_factory()
    try:
        return _render_with_db(request, name, context, status_code, auth, db, headers)
    finally:
        if own_db:
            db.close()


def _render_with_db(
    request: Request,
    name: str,
    context: dict[str, Any] | None,
    status_code: int,
    auth: Auth | None,
    db: OrmSession,
    headers: dict[str, str] | None,
) -> HTMLResponse:
    templates: Jinja2Templates = request.app.state.templates
    settings = request.app.state.settings
    store: SettingsStore = request.app.state.settings_store

    user = auth.user
    prefs = normalize_prefs(user.preferences if user else None)
    if user is None:
        theme_cookie = request.cookies.get("arc_theme", "")
        if theme_cookie in PREF_CHOICES["theme"]:
            prefs["theme"] = theme_cookie
    unread = 0
    if user is not None:
        unread = int(
            db.execute(
                select(func.count())
                .select_from(Notification)
                .where(Notification.user_id == user.id, Notification.read_at.is_(None))
            ).scalar_one()
        )

    ctx: dict[str, Any] = {
        "request": request,
        "settings": settings,
        "auth": auth,
        "user": user,
        "csrf_token": auth.csrf_token,
        "flashes": pop_flashes(auth, db),
        "prefs": prefs,
        "unread_notifications": unread,
        "current_path": request.url.path,
        "asset_version": __version__,
        "now": utcnow(),
        "installer_url": f"{settings.app_base_url}/i",
        "store": store,
    }
    ctx.update(context or {})
    return templates.TemplateResponse(
        request=request, name=name, context=ctx, status_code=status_code, headers=headers
    )
