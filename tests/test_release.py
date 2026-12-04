"""Релизные архивы: состав частей, максимальное сжатие, контрольные суммы."""

from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
import tarfile
import tomllib
import zipfile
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


def test_version_is_the_same_everywhere():
    import arc
    import arcverify

    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        expected = tomllib.load(fh)["project"]["version"]
    assert arc.__version__ == expected
    assert arcverify.__version__ == expected
    cargo = (REPO_ROOT / "client" / "Cargo.toml").read_text(encoding="utf-8")
    if cargo:
        assert f'version = "{expected}"' in cargo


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
    client = out / f"arc-v{version}-client.tar.xz"
    panel = out / f"arc-v{version}-wispbyte.zip"
    has_client = (REPO_ROOT / "client").is_dir()
    assert full.is_file() and server.is_file() and panel.is_file()
    assert client.is_file() == has_client
    assert full.read_bytes()[:6] == b"\xfd7zXZ\x00"

    tracked = _tracked_files()
    server_files = {name for name in tracked if not name.startswith(("tests/", "client/"))}
    assert _members(full, f"arc-v{version}-full") == tracked
    assert _members(server, f"arc-v{version}-server") == server_files
    if has_client:
        assert _members(client, f"arc-v{version}-client") == {
            name for name in tracked if name.startswith("client/")
        }
    with zipfile.ZipFile(panel) as archive:
        assert set(archive.namelist()) == server_files

    expected = {full.name: _sha256(full), server.name: _sha256(server), panel.name: _sha256(panel)}
    if has_client:
        expected[client.name] = _sha256(client)
    sums = dict(reversed(line.split("  ")) for line in (out / "SHA256SUMS.txt").read_text().splitlines())
    assert sums == expected

    commit = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    notes = (out / "RELEASE.txt").read_text(encoding="utf-8")
    assert f"ARC v{version}" in notes
    assert commit in notes
    assert panel.name in notes
    assert ("не собран" in notes) is (not has_client)

    again = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True)
    assert again.returncode == 2
    assert "уже собрана" in again.stderr


def test_windows_client_is_copied_only_with_a_real_pe_file(tmp_path: Path):
    version = release.read_version(REPO_ROOT)
    fake = tmp_path / "arc-client.exe"
    fake.write_bytes(b"\x7fELF not a windows binary")
    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(out), "--parts", "server", "--exe", str(fake)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert "MZ" in proc.stderr
    assert not (out / f"v{version}" / "arc-client.exe").exists()

    fake.write_bytes(b"MZ" + b"\x00" * 64)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(out), "--parts", "server", "--exe", str(fake)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    copied = out / f"v{version}" / "arc-client.exe"
    assert copied.read_bytes() == fake.read_bytes()
    assert f"{_sha256(copied)}  arc-client.exe" in (out / f"v{version}" / "SHA256SUMS.txt").read_text()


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
