"""Проверки работоспособности и готовности. Секреты и настройки не раскрываются."""

from __future__ import annotations

import os
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session as OrmSession

from arc.config import Settings
from arc.deps import get_db, get_settings, get_storage
from arc.storage import Storage

router = APIRouter(tags=["health"])


@router.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    """Процесс жив и отвечает. База данных не проверяется."""
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False)
def readyz(
    db: Annotated[OrmSession, Depends(get_db)],
    storage: Annotated[Storage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> JSONResponse:
    """Сервис готов: база отвечает, хранилище доступно на запись."""
    checks = {"database": False, "storage": False}
    try:
        db.execute(text("SELECT 1"))
        checks["database"] = True
    except Exception:  # noqa: BLE001
        checks["database"] = False
    try:
        probe = storage.path("tmp") / ".readyz"
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        checks["storage"] = True
    except Exception:  # noqa: BLE001
        checks["storage"] = False

    ready = all(checks.values())
    return JSONResponse(
        {"status": "ready" if ready else "not_ready", "checks": checks},
        status_code=200 if ready else 503,
        headers={"Cache-Control": "no-store"},
    )
