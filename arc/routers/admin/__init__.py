"""Маршруты административной панели."""

from fastapi import APIRouter

from arc.routers.admin import catalog, files, ops, people

router = APIRouter()
router.include_router(catalog.router)
router.include_router(files.router)
router.include_router(people.router)
router.include_router(ops.router)

__all__ = ["router"]
