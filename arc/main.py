"""Точка входа для ASGI-сервера: ``uvicorn arc.main:app``."""

from arc.app import create_app

app = create_app()
