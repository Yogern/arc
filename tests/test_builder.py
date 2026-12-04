"""Сборщик ARC Builder: его тесты лежат отдельно и запускаются своим процессом.

Пакет ``arcbuilder`` использует только стандартную библиотеку и не зависит от
сервера ARC, поэтому его набор тестов (``builder/tests``) самодостаточен. Здесь
он запускается отдельным процессом: так один запуск ``python -m pytest``
проверяет и сервер, и сборщик, а одноимённые ``conftest.py`` не мешают друг другу.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILDER_TESTS = REPO_ROOT / "builder" / "tests"


def test_builder_has_no_third_party_imports():
    """Сборщик должен работать на чистом Python: никаких импортов сервера и его зависимостей."""
    forbidden = {"arc", "arcverify", "fastapi", "sqlalchemy", "pydantic", "httpx", "uvicorn", "alembic"}
    for path in sorted((REPO_ROOT / "builder").rglob("*.py")):
        if BUILDER_TESTS in path.parents:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if not stripped.startswith(("import ", "from ")):
                continue
            words = stripped.removeprefix("from ").removeprefix("import ").replace(".", " ").split()
            roots = {word for word in words if word.isidentifier()}
            assert not (roots & forbidden), f"{path.relative_to(REPO_ROOT)}:{number}: {stripped}"


def test_builder_suite_passes():
    if not BUILDER_TESTS.is_dir():
        pytest.skip("сборщик отсутствует в этой копии проекта")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "builder/tests", "-q", "-p", "no:warnings"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-2000:]
