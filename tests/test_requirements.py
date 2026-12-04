"""requirements.txt для хостингов должен совпадать с pyproject.toml."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _requirements() -> list[str]:
    lines = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def _pyproject() -> dict:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)


def test_requirements_match_pyproject():
    project = _pyproject()["project"]
    expected = list(project["dependencies"]) + list(project["optional-dependencies"]["postgres"])
    assert sorted(_requirements()) == sorted(expected)


def test_requirements_are_pinned_or_bounded():
    for requirement in _requirements():
        assert any(marker in requirement for marker in ("==", ">=", "~=")), requirement
