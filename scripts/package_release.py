#!/usr/bin/env python3
"""Сборка релизных архивов ARC.

Правила (подробнее — docs/releases.md):

- версия всегда берётся из ``pyproject.toml``;
- каждый архив — tar + xz (LZMA2, пресет 9e, lc=4, pb=0): максимальное сжатие;
- каждая версия собирается в свою папку ``dist/v<версия>/``;
- уже собранную версию не перезаписывают — для новой сборки нужна новая версия.

Примеры:

    python scripts/package_release.py                  # full + server + client + builder
    python scripts/package_release.py --parts full     # только полный архив
    python scripts/package_release.py --parts builder  # только сборщик и ZIP для панели
    python scripts/package_release.py --out /tmp/out   # другая папка для сборки
    python scripts/package_release.py --exe /path/arc-client.exe  # добавить сборку Windows-клиента
    # вместе с --exe рядом кладутся arc-client.json и arc-client-README.txt
"""

from __future__ import annotations

import argparse
import hashlib
import io
import lzma
import os
import subprocess
import sys
import tarfile
import time
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PARTS = ("full", "server", "client", "builder")
PART_TITLES = {
    "full": "весь проект: сервер, документация, тесты, миграции",
    "server": "серверная часть: всё для запуска, без tests/, client/ и builder/",
    "client": "клиентская часть: Windows-клиент (client/)",
    "builder": "сборщик: отдельный сервер сборки без зависимостей (builder/)",
    "wispbyte": "серверная часть в ZIP для файлового менеджера панели: файлы в корне архива",
    "builder-wispbyte": "сборщик в ZIP для файлового менеджера панели: файлы в корне архива",
    "exe": "собранный клиент для Windows (x86_64, без цифровой подписи)",
    "exe-config": "файл настроек клиента: адрес сервера ARC",
    "exe-readme": "краткая инструкция пользователя клиента",
}
PART_SHORT = {
    "full": "весь проект",
    "server": "серверная часть",
    "client": "клиентская часть (Windows-клиент)",
    "builder": "сборщик (builder/)",
}
CLIENT_DIR = "client/"
# Файлы, которые кладутся рядом с arc-client.exe: настройки и инструкция.
CLIENT_EXTRAS = (
    ("client/arc-client.json", "exe-config"),
    ("client/arc-client-README.txt", "exe-readme"),
)
TESTS_DIR = "tests/"
BUILDER_DIR = "builder/"
BUILDER_TESTS_DIR = "builder/tests/"

# xz: пресет 9 (словарь 64 МиБ) + EXTREME (максимальный поиск совпадений).
# lc=4 и pb=0 подобраны замером на исходном коде ARC: для текста это на ~0,3 % меньше,
# чем пресет 9e по умолчанию (lc=3, pb=2), и на ~26 % меньше, чем zip/gzip -9.
XZ_FILTERS = [
    {
        "id": lzma.FILTER_LZMA2,
        "preset": 9 | lzma.PRESET_EXTREME,
        "dict_size": 64 << 20,
        "lc": 4,
        "pb": 0,
        "nice_len": 273,
        "mf": lzma.MF_BT4,
    }
]

# Папки, которые никогда не попадают в релиз, даже если попали в индекс git.
FORBIDDEN_DIRS = (
    ".git/",
    ".venv/",
    "venv/",
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
    "node_modules/",
    "data/",
    "storage/",
    "dist/",
)
# Секреты и рабочие данные: релиз не должен их содержать.
FORBIDDEN_NAMES = (".env", "dev-secrets.json")
FORBIDDEN_SUFFIXES = (".pem", ".key", ".db", ".db-wal", ".db-shm", ".pyc")

WALK_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        "data",
        "storage",
        "dist",
        "build",
    }
)


@dataclass(frozen=True)
class Archive:
    part: str
    name: str
    path: Path
    files: int
    size: int
    sha256: str


def read_version(root: Path = ROOT) -> str:
    """Версия проекта из pyproject.toml."""
    with (root / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)
    version = str(data.get("project", {}).get("version", "")).strip()
    if not version:
        raise SystemExit("в pyproject.toml не указана версия проекта (project.version)")
    return version


def select_files(paths: list[str], part: str) -> list[str]:
    """Какие файлы входят в архив данной части."""
    if part == "full":
        return list(paths)
    if part == "server":
        return [p for p in paths if not p.startswith((TESTS_DIR, CLIENT_DIR, BUILDER_DIR))]
    if part == "client":
        return [p for p in paths if p.startswith(CLIENT_DIR)]
    if part == "builder":
        return [p for p in paths if p.startswith(BUILDER_DIR) and not p.startswith(BUILDER_TESTS_DIR)]
    raise ValueError(f"неизвестная часть: {part}")


def pack_order(paths: list[str]) -> list[str]:
    """Порядок записей в tar: файлы с одинаковым расширением лежат рядом.

    xz сжимает поток целиком, поэтому похожие файлы подряд сжимаются лучше.
    """
    return sorted(paths, key=lambda p: (Path(p).suffix.lower(), p))


def _walk(root: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in WALK_SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath, name)
            if path.is_file() and not path.is_symlink():
                found.append(path.relative_to(root).as_posix())
    return sorted(found)


def list_files(root: Path = ROOT) -> list[str]:
    """Относительные пути файлов проекта: по индексу git, а без git — обходом дерева."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached"],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return _walk(root)
    names = [name for name in proc.stdout.decode("utf-8").split("\0") if name]
    return sorted(name for name in names if (root / name).is_file())


def check_release_files(paths: list[str]) -> None:
    """Релиз не должен содержать секреты, рабочие данные и чужие сборки."""
    bad = [
        p
        for p in paths
        if p.startswith(FORBIDDEN_DIRS)
        or Path(p).name in FORBIDDEN_NAMES
        or Path(p).suffix.lower() in FORBIDDEN_SUFFIXES
    ]
    if bad:
        listing = "\n".join(f"  - {p}" for p in bad[:20])
        raise SystemExit(f"в релиз попали запрещённые файлы:\n{listing}")


def git_commit(root: Path = ROOT) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return proc.stdout.decode("ascii", "replace").strip() or None


def git_commit_time(root: Path = ROOT) -> int | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "log", "-1", "--format=%ct"],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    value = proc.stdout.decode("ascii", "replace").strip()
    return int(value) if value.isdigit() else None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_archive(root: Path, out_path: Path, rel_paths: list[str], prefix: str, mtime: int) -> None:
    """Записать tar.xz с максимальным сжатием и воспроизводимыми метаданными."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with (
        lzma.open(out_path, "wb", format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, filters=XZ_FILTERS) as raw,
        tarfile.open(fileobj=raw, mode="w|", format=tarfile.GNU_FORMAT) as tar,
    ):
        for rel in pack_order(rel_paths):
            source = root / rel
            data = source.read_bytes()
            info = tarfile.TarInfo(f"{prefix}/{rel}")
            info.size = len(data)
            info.mtime = mtime
            info.mode = 0o755 if os.access(source, os.X_OK) else 0o644
            info.type = tarfile.REGTYPE
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))


def write_zip(root: Path, out_path: Path, rel_paths: list[str], mtime: int, strip: str = "") -> None:
    """ZIP без общей папки: файлы лежат в корне архива.

    Файловые менеджеры хостингов (Pterodactyl и подобные) распаковывают ZIP
    в текущий каталог сервера и не работают с tar.xz. Параметр ``strip``
    убирает префикс пути: так ``builder/start.py`` становится ``start.py``.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.gmtime(mtime)[:6]
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for rel in sorted(rel_paths):
            source = root / rel
            info = zipfile.ZipInfo(rel.removeprefix(strip), date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if os.access(source, os.X_OK) else 0o644) << 16
            archive.writestr(info, source.read_bytes())


def build_wispbyte_zip(root: Path, out_dir: Path, version: str, rel_paths: list[str], mtime: int) -> Archive:
    name = f"arc-v{version}-wispbyte.zip"
    path = out_dir / name
    write_zip(root, path, rel_paths, mtime)
    return Archive(
        part="wispbyte",
        name=name,
        path=path,
        files=len(rel_paths),
        size=path.stat().st_size,
        sha256=sha256_file(path),
    )


def build_builder_zip(root: Path, out_dir: Path, version: str, rel_paths: list[str], mtime: int) -> Archive:
    """ZIP сборщика для панели: ``start.py`` и ``arcbuilder/`` лежат в корне архива."""
    name = f"arc-v{version}-builder-wispbyte.zip"
    path = out_dir / name
    write_zip(root, path, rel_paths, mtime, strip=BUILDER_DIR)
    return Archive(
        part="builder-wispbyte",
        name=name,
        path=path,
        files=len(rel_paths),
        size=path.stat().st_size,
        sha256=sha256_file(path),
    )


def copy_windows_client(source: Path, out_dir: Path) -> Archive:
    """Скопировать собранный ``arc-client.exe`` в папку версии."""
    data = source.read_bytes()
    if data[:2] != b"MZ":
        raise SystemExit(f"{source} не является исполняемым файлом Windows (нет сигнатуры MZ)")
    name = "arc-client.exe"
    path = out_dir / name
    path.write_bytes(data)
    return Archive(
        part="exe",
        name=name,
        path=path,
        files=1,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def copy_client_extra(root: Path, out_dir: Path, rel_path: str, part: str) -> Archive:
    """Копирует файл из ``client/`` в папку версии (рядом с ``arc-client.exe``)."""
    source = root / rel_path
    if not source.is_file():
        raise SystemExit(f"файл {source} не найден")
    path = out_dir / source.name
    path.write_bytes(source.read_bytes())
    return Archive(
        part=part,
        name=path.name,
        path=path,
        files=1,
        size=path.stat().st_size,
        sha256=sha256_file(path),
    )


def build_part(
    root: Path, out_dir: Path, version: str, part: str, rel_paths: list[str], mtime: int
) -> Archive:
    name = f"arc-v{version}-{part}.tar.xz"
    path = out_dir / name
    write_archive(root, path, rel_paths, f"arc-v{version}-{part}", mtime)
    return Archive(
        part=part,
        name=name,
        path=path,
        files=len(rel_paths),
        size=path.stat().st_size,
        sha256=sha256_file(path),
    )


def release_notes(version: str, commit: str | None, built: list[Archive], skipped: list[str]) -> str:
    lines = [
        f"ARC v{version}",
        "",
        f"Дата сборки: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}",
        f"Коммит: {commit or 'нет данных (сборка вне git)'}",
        "",
        "Состав:",
    ]
    for item in built:
        lines.append(f"  {item.name} — {PART_TITLES[item.part]}; {item.files} файлов, {item.size} байт")
    for part in skipped:
        lines.append(f"  arc-v{version}-{part}.tar.xz — не собран: {PART_SHORT[part]} отсутствует в проекте")
    lines += [
        "",
        "Формат: tar + xz (LZMA2, пресет 9e, lc=4, pb=0) — максимальное сжатие;",
        "ZIP — только для загрузки через панель: "
        f"arc-v{version}-wispbyte.zip (сервер) и arc-v{version}-builder-wispbyte.zip (сборщик).",
        "arc-client.exe собран без цифровой подписи: Windows SmartScreen может показать предупреждение.",
        "",
        "Как распаковать:",
        f"  Windows 10/11: tar -xf arc-v{version}-full.tar.xz   (PowerShell или cmd)",
        "                  либо 7-Zip / WinRAR.",
        f"  Linux/macOS:   tar -xJf arc-v{version}-full.tar.xz",
        "",
        "Проверка целостности:",
        "  Linux/macOS:   sha256sum -c SHA256SUMS.txt",
        "  Windows:       Get-FileHash <файл> -Algorithm SHA256",
        "",
    ]
    return "\n".join(lines)


def build_release(
    root: Path, out_root: Path, parts: list[str], version: str, exe: Path | None = None
) -> tuple[list[Archive], list[str]]:
    """Собрать архивы версии. Возвращает (собранные архивы, пропущенные части)."""
    out_dir = out_root / f"v{version}"
    if (out_dir / "SHA256SUMS.txt").exists():
        raise SystemExit(
            f"версия v{version} уже собрана в {out_dir}. "
            "Каждая версия собирается один раз: увеличьте версию в pyproject.toml."
        )
    paths = list_files(root)
    check_release_files(paths)
    mtime = git_commit_time(root) or int(time.time())
    built: list[Archive] = []
    skipped: list[str] = []
    server_paths: list[str] = []
    builder_paths: list[str] = []
    for part in parts:
        rel_paths = select_files(paths, part)
        if not rel_paths:
            skipped.append(part)
            continue
        built.append(build_part(root, out_dir, version, part, rel_paths, mtime))
        if part == "server":
            server_paths = rel_paths
        if part == "builder":
            builder_paths = rel_paths
    out_dir.mkdir(parents=True, exist_ok=True)
    if server_paths:
        built.append(build_wispbyte_zip(root, out_dir, version, server_paths, mtime))
    if builder_paths:
        built.append(build_builder_zip(root, out_dir, version, builder_paths, mtime))
    if exe is not None:
        built.append(copy_windows_client(exe, out_dir))
        for rel_path, part in CLIENT_EXTRAS:
            built.append(copy_client_extra(root, out_dir, rel_path, part))
    (out_dir / "SHA256SUMS.txt").write_text(
        "".join(f"{item.sha256}  {item.name}\n" for item in built), encoding="utf-8"
    )
    (out_dir / "RELEASE.txt").write_text(
        release_notes(version, git_commit(root), built, skipped), encoding="utf-8"
    )
    return built, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Сборка релизных архивов ARC (tar.xz, максимальное сжатие).",
    )
    parser.add_argument(
        "--out", type=Path, default=ROOT / "dist", help="папка для сборки (по умолчанию dist/)"
    )
    parser.add_argument(
        "--parts",
        default=",".join(PARTS),
        help="части через запятую: full, server, client, builder (по умолчанию все)",
    )
    parser.add_argument("--version", help="версия вместо значения из pyproject.toml")
    parser.add_argument(
        "--exe",
        type=Path,
        help="путь к собранному arc-client.exe: файл попадёт в папку версии и в SHA256SUMS.txt",
    )
    args = parser.parse_args(argv)

    parts = [p.strip() for p in args.parts.split(",") if p.strip()]
    unknown = [p for p in parts if p not in PARTS]
    if not parts or unknown:
        parser.error(f"части могут быть только: {', '.join(PARTS)}")

    version = args.version or read_version(ROOT)
    explicit = args.parts != ",".join(PARTS)
    try:
        exe = args.exe.resolve() if args.exe else None
        if exe is not None and not exe.is_file():
            raise SystemExit(f"файл {exe} не найден")
        built, skipped = build_release(ROOT, args.out.resolve(), parts, version, exe)
    except SystemExit as exc:
        if exc.code and not isinstance(exc.code, int):
            print(str(exc), file=sys.stderr)
            return 2
        raise
    for item in built:
        print(f"{item.name}: {item.files} файлов, {item.size} байт, sha256 {item.sha256}")
    for part in skipped:
        message = f"часть {part} отсутствует в проекте — архив не собран"
        if explicit:
            print(message, file=sys.stderr)
            return 2
        print(message)
    print(f"готово: {args.out.resolve() / f'v{version}'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
