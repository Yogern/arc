"""Архивы: проверка, безопасная распаковка, сборка ZIP, типы пакетов."""

from __future__ import annotations

import hashlib
import stat
import zipfile
from pathlib import Path

import pytest
from arcbuilder import archive
from arcbuilder.archive import ArchiveError, FileEntry


def make_zip(path: Path, entries: dict[str, bytes], *, mode: int | None = None) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive_file:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 2, 3, 4, 6))
            if mode is not None:
                info.external_attr = mode << 16
            archive_file.writestr(info, data)
    return path


def entry(size: int = 1) -> FileEntry:
    return FileEntry(size=size, date_time=(2026, 1, 2, 3, 4, 6))


@pytest.mark.parametrize(
    "name",
    [
        "",
        "../evil",
        "a/../../b",
        "/abs",
        "//server/share",
        "C:/x",
        "C:\\x",
        "a//b",
        "a/./b",
        "x\x00y",
        "a\nb",
    ],
)
def test_unsafe_names(name: str) -> None:
    assert archive.is_unsafe_name(name)


@pytest.mark.parametrize("name", ["a", "a/b/c.txt", "dir/", "Папка/файл.txt", "a b/c-d_e.txt"])
def test_safe_names(name: str) -> None:
    assert not archive.is_unsafe_name(name)


@pytest.mark.parametrize(
    "part",
    ["", "con", "CON.txt", "lpt1", "nul", "a:b", "a?b", 'a"b', "a|b", "a*b", "trailing ", "dot."],
)
def test_windows_unsafe_parts(part: str) -> None:
    assert archive.windows_unsafe_part(part)


@pytest.mark.parametrize("part", ["app", "readme.txt", "Мой файл (1).exe", "com", "lpt", "com0"])
def test_windows_safe_parts(part: str) -> None:
    assert not archive.windows_unsafe_part(part)


def test_extract_and_limits(tmp_path: Path) -> None:
    source = make_zip(tmp_path / "src.zip", {"app/main.py": b"print(1)\n", "app/data/x.bin": b"\0" * 100})
    files = archive.extract_zip(source, tmp_path / "out", max_files=10, max_bytes=1 << 20)
    assert sorted(files) == ["app/data/x.bin", "app/main.py"]
    assert files["app/data/x.bin"].size == 100
    assert (tmp_path / "out" / "app" / "main.py").read_bytes() == b"print(1)\n"

    with pytest.raises(ArchiveError, match="слишком много"):
        archive.extract_zip(source, tmp_path / "o2", max_files=1, max_bytes=1 << 20)
    with pytest.raises(ArchiveError, match="распакованный размер"):
        archive.extract_zip(source, tmp_path / "o3", max_files=10, max_bytes=50)


def test_extract_rejects_traversal_and_odd_entries(tmp_path: Path) -> None:
    for index, name in enumerate(["../evil.txt", "a/../../evil.txt", "/abs.txt", "back\\slash.txt"]):
        source = make_zip(tmp_path / f"bad{index}.zip", {name: b"x"})
        with pytest.raises(ArchiveError):
            archive.extract_zip(source, tmp_path / f"out{index}", max_files=10, max_bytes=1 << 20)
    assert not (tmp_path / "evil.txt").exists()

    symlink = make_zip(tmp_path / "link.zip", {"link": b"/etc/passwd"}, mode=stat.S_IFLNK | 0o777)
    with pytest.raises(ArchiveError, match="символические"):
        archive.extract_zip(symlink, tmp_path / "out-link", max_files=10, max_bytes=1 << 20)

    duplicate = tmp_path / "dup.zip"
    with zipfile.ZipFile(duplicate, "w") as archive_file:
        archive_file.writestr("same.txt", b"1")
        archive_file.writestr("same.txt", b"2")
    with pytest.raises(ArchiveError, match="повторяющиеся"):
        archive.extract_zip(duplicate, tmp_path / "out-dup", max_files=10, max_bytes=1 << 20)


def test_extract_rejects_zip_bomb(tmp_path: Path) -> None:
    source = tmp_path / "bomb.zip"
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive_file:
        archive_file.writestr("big.bin", b"\0" * (4 << 20))
    with pytest.raises(ArchiveError, match="zip bomb"):
        archive.extract_zip(source, tmp_path / "out", max_files=10, max_bytes=64 << 20)


def test_extract_rejects_broken_archive(tmp_path: Path) -> None:
    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"not a zip at all")
    with pytest.raises(ArchiveError, match="повреждён"):
        archive.extract_zip(broken, tmp_path / "out", max_files=10, max_bytes=1 << 20)


def test_write_zip_is_reproducible(tmp_path: Path) -> None:
    sources = tmp_path / "src"
    (sources / "b").mkdir(parents=True)
    (sources / "a.txt").write_bytes(b"a")
    (sources / "b" / "c.txt").write_bytes(b"c")
    entries = [("b/c.txt", sources / "b" / "c.txt", entry(1)), ("a.txt", sources / "a.txt", entry(1))]
    first = tmp_path / "1.zip"
    second = tmp_path / "2.zip"
    archive.write_zip(entries, first)
    archive.write_zip(list(reversed(entries)), second, top_level="App-1.0")
    with zipfile.ZipFile(first) as archive_file:
        assert archive_file.namelist() == ["a.txt", "b/c.txt"]
    with zipfile.ZipFile(second) as archive_file:
        assert archive_file.namelist() == ["App-1.0/a.txt", "App-1.0/b/c.txt"]
        assert archive_file.read("App-1.0/a.txt") == b"a"
        assert archive_file.getinfo("App-1.0/a.txt").date_time == (2026, 1, 2, 3, 4, 6)
    stored = tmp_path / "3.zip"
    archive.write_zip(entries, stored, store=True)
    with zipfile.ZipFile(stored) as archive_file:
        assert archive_file.getinfo("a.txt").compress_type == zipfile.ZIP_STORED


def test_detect_kind(tmp_path: Path) -> None:
    (tmp_path / "app.exe").write_bytes(b"MZ" + b"\0" * 100)
    (tmp_path / "setup.msi").write_bytes(archive.OLE_MAGIC + b"\0" * 100)
    (tmp_path / "plain.bin").write_bytes(b"just bytes")
    (tmp_path / "broken.zip").write_bytes(b"PK\x03\x04" + b"\0" * 20)
    assert archive.detect_kind(tmp_path / "app.exe") == "exe"
    assert archive.detect_kind(tmp_path / "setup.msi") == "msi"
    assert archive.detect_kind(tmp_path / "plain.bin") == "unknown"
    assert archive.detect_kind(tmp_path / "broken.zip") == "corrupt_zip"
    assert archive.detect_kind(make_zip(tmp_path / "p.zip", {"a.txt": b"a"})) == "zip"
    assert archive.detect_kind(make_zip(tmp_path / "p.msix", {"AppxManifest.xml": b"<x/>"})) == "msix"
    assert (
        archive.detect_kind(
            make_zip(tmp_path / "p.msixbundle", {"AppxMetadata/AppxBundleManifest.xml": b"<x/>"})
        )
        == "msixbundle"
    )


def test_validate_package(tmp_path: Path) -> None:
    package = make_zip(tmp_path / "result.zip", {"app/main.py": b"print(1)\n"})
    assert archive.validate_package(package, "App.zip", max_bytes=1 << 20, max_files=10) == "zip"
    msix = make_zip(tmp_path / "result.msix", {"AppxManifest.xml": b"<Package/>", "app.exe": b"MZ"})
    assert archive.validate_package(msix, "App.MSIX", max_bytes=1 << 20, max_files=10) == "msix"
    with pytest.raises(ArchiveError, match="не соответствует"):
        # Обычный ZIP нельзя выдать за MSIX: ARC определяет тип по содержимому.
        archive.validate_package(package, "App.msix", max_bytes=1 << 20, max_files=10)

    with pytest.raises(ArchiveError, match="расширение"):
        archive.validate_package(package, "App.tar.gz", max_bytes=1 << 20, max_files=10)
    with pytest.raises(ArchiveError, match="не соответствует"):
        archive.validate_package(package, "App.exe", max_bytes=1 << 20, max_files=10)
    with pytest.raises(ArchiveError, match="лимит"):
        archive.validate_package(package, "App.zip", max_bytes=10, max_files=10)

    empty = tmp_path / "empty.zip"
    empty.write_bytes(b"")
    with pytest.raises(ArchiveError, match="пуст"):
        archive.validate_package(empty, "App.zip", max_bytes=1 << 20, max_files=10)

    unsafe = make_zip(tmp_path / "unsafe.zip", {"app/con.txt": b"x"})
    with pytest.raises(ArchiveError, match="Windows"):
        archive.validate_package(unsafe, "App.zip", max_bytes=1 << 20, max_files=10)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("*.txt", "a.txt", True),
        ("*.txt", "dir/a.txt", False),
        ("**/*.txt", "dir/a.txt", True),
        ("**/*.txt", "a.txt", True),
        ("**/*.txt", "dir/sub/a.txt", True),
        ("src/**", "src/a/b.py", True),
        ("src/**", "srcx/a.py", False),
        ("app?.exe", "app1.exe", True),
        ("app[12].exe", "app2.exe", True),
        ("app[12].exe", "app3.exe", False),
        ("app[!12].exe", "app3.exe", True),
        ("readme.md", "readme.md", True),
    ],
)
def test_glob(pattern: str, path: str, expected: bool) -> None:
    assert bool(archive.glob_to_regex(pattern).match(path)) is expected


def test_hashes_copies_and_free_space(tmp_path: Path) -> None:
    source = tmp_path / "file.bin"
    source.write_bytes(b"abc" * 100)
    assert archive.sha256_file(source) == hashlib.sha256(b"abc" * 100).hexdigest()
    assert archive.copy_file(source, tmp_path / "sub" / "copy.bin", max_bytes=1000) == 300
    with pytest.raises(ArchiveError, match="лимит"):
        archive.copy_file(source, tmp_path / "sub" / "big.bin", max_bytes=100)
    assert archive.free_space(tmp_path / "missing" / "deep") > 0
