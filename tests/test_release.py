"""Релизные архивы: состав частей, максимальное сжатие, контрольные суммы."""

from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "package_release.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("arc_package_release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # нужен dataclass при from __future__ import annotations
    spec.loader.exec_module(module)
    return module


release = _load_script()


def _tracked_files() -> set[str]:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files"],
        check=True,
        capture_output=True,
        text=True,
    )
    return set(proc.stdout.splitlines())


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _members(path: Path, prefix: str) -> set[str]:
    with tarfile.open(path, "r:xz") as tar:
        names = [member.name for member in tar.getmembers()]
    assert all(not name.startswith("/") and ".." not in name.split("/") for name in names)
    assert all(name.startswith(f"{prefix}/") for name in names)
    return {name.removeprefix(f"{prefix}/") for name in names}


def test_version_comes_from_pyproject():
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        expected = tomllib.load(fh)["project"]["version"]
    assert release.read_version(REPO_ROOT) == expected


def test_parts_split_the_project():
    files = ["README.md", "arc/app.py", "tests/test_app.py", "client/main.py", "client/ui/window.py"]
    assert release.select_files(files, "full") == files
    assert release.select_files(files, "server") == ["README.md", "arc/app.py"]
    assert release.select_files(files, "client") == ["client/main.py", "client/ui/window.py"]
    with pytest.raises(ValueError):
        release.select_files(files, "database")


def test_pack_order_groups_files_by_extension():
    assert release.pack_order(["a.py", "b.html", "c.py", "d.JS"]) == ["b.html", "d.JS", "a.py", "c.py"]


def test_release_never_contains_secrets_or_build_artifacts():
    release.check_release_files(["arc/app.py", ".env.example", "docs/api.md", "client/main.py"])
    for bad in (".env", "certs/key.pem", "data/arc.db", "dist/v0.1.0/arc.tar.xz", ".venv/bin/python"):
        with pytest.raises(SystemExit):
            release.check_release_files(["arc/app.py", bad])


def test_cli_builds_versioned_archives(tmp_path: Path):
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("нужен git-репозиторий")
    version = release.read_version(REPO_ROOT)
    command = [sys.executable, str(SCRIPT), "--out", str(tmp_path)]
    proc = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr

    out = tmp_path / f"v{version}"
    full = out / f"arc-v{version}-full.tar.xz"
    server = out / f"arc-v{version}-server.tar.xz"
    assert full.is_file() and server.is_file()
    assert not (out / f"arc-v{version}-client.tar.xz").exists()
    assert full.read_bytes()[:6] == b"\xfd7zXZ\x00"

    tracked = _tracked_files()
    assert _members(full, f"arc-v{version}-full") == tracked
    assert _members(server, f"arc-v{version}-server") == {
        name for name in tracked if not name.startswith(("tests/", "client/"))
    }

    sums = dict(reversed(line.split("  ")) for line in (out / "SHA256SUMS.txt").read_text().splitlines())
    assert sums == {full.name: _sha256(full), server.name: _sha256(server)}

    commit = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    notes = (out / "RELEASE.txt").read_text(encoding="utf-8")
    assert f"ARC v{version}" in notes
    assert commit in notes
    assert "не собран" in notes

    again = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True)
    assert again.returncode == 2
    assert "уже собрана" in again.stderr


def test_client_part_is_not_faked(tmp_path: Path):
    if (REPO_ROOT / "client").is_dir():
        pytest.skip("клиент появился в репозитории — проверка не нужна")
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(tmp_path), "--parts", "client"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert "client" in proc.stderr
    assert not list(tmp_path.rglob("*.tar.xz"))
