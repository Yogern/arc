"""Работа с архивами: безопасная распаковка, сборка ZIP, проверка результата.

Правила повторяют проверки основного сервера ARC (иначе сборщик отправил бы
пакет, который ARC всё равно отклонит), но дополнительно следят за лимитами
самого сборщика: числом файлов, распакованным размером и местом на диске.
"""

from __future__ import annotations

import os
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .util import format_size

CHUNK = 256 * 1024
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP_MAGIC = b"PK\x03\x04"
# Лимиты, которые применяет ARC к любому ZIP в каталоге.
MAX_ZIP_UNCOMPRESSED = 8 * 1024 * 1024 * 1024
MAX_ZIP_RATIO = 200

CONTENT_TYPES = {
    "exe": "application/vnd.microsoft.portable-executable",
    "msi": "application/x-msi",
    "msix": "application/vnd.ms-appx",
    "msixbundle": "application/vnd.ms-appxbundle",
    "zip": "application/zip",
}
EXTENSION_TYPES = {
    ".exe": "exe",
    ".msi": "msi",
    ".msix": "msix",
    ".msixbundle": "msixbundle",
    ".zip": "zip",
}
ZIP_KINDS = frozenset({"zip", "msix", "msixbundle"})
KIND_LABELS = {
    "exe": "исполняемый файл Windows (.exe)",
    "msi": "установщик Windows Installer (.msi)",
    "msix": "пакет MSIX (.msix)",
    "msixbundle": "пакет MSIX Bundle (.msixbundle)",
    "zip": "ZIP-архив",
    "unknown": "неизвестный формат",
}

WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{digit}" for digit in "123456789"}
    | {f"lpt{digit}" for digit in "123456789"}
)
WINDOWS_FORBIDDEN = re.compile(r'[<>:"\\|?*\x00-\x1f]')


class ArchiveError(ValueError):
    """Архив или пакет не прошёл проверку. Сообщение можно показать администратору."""


@dataclass(frozen=True)
class FileEntry:
    """Файл, извлечённый из архива исходников."""

    size: int
    date_time: tuple[int, int, int, int, int, int]


@dataclass(frozen=True)
class ZipSummary:
    entries: int
    total_uncompressed: int
    total_compressed: int
    largest_entry: int

    @property
    def ratio(self) -> float:
        return self.total_uncompressed / self.total_compressed if self.total_compressed > 0 else 0.0


def extension_of(filename: str) -> str:
    lowered = (filename or "").lower()
    if lowered.endswith(".msixbundle"):
        return ".msixbundle"
    return Path(lowered).suffix


def is_unsafe_name(name: str) -> bool:
    """Имена, которые нельзя безопасно извлечь: абсолютные пути, ``..``, диски, управляющие символы."""
    if not name or "\x00" in name:
        return True
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("//"):
        return True
    if len(normalized) >= 2 and normalized[1] == ":":
        return True
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in name):
        return True
    trimmed = normalized[:-1] if normalized.endswith("/") else normalized
    return not trimmed or any(part in {"", ".", ".."} for part in trimmed.split("/"))


def windows_unsafe_part(part: str) -> bool:
    """Компонент пути, который Windows не сможет создать при распаковке."""
    if not part or part.endswith((" ", ".")):
        return True
    if WINDOWS_FORBIDDEN.search(part):
        return True
    return part.split(".", 1)[0].lower() in WINDOWS_RESERVED


def _entry_mode(info: zipfile.ZipInfo) -> int:
    return (info.external_attr >> 16) & 0o170000


def inspect_zip(path: Path, *, max_entries: int, max_uncompressed: int) -> ZipSummary:
    """Проверяет ZIP по центральному каталогу, без распаковки."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError(f"архив повреждён или не является ZIP-файлом: {exc}") from exc

    if len(infos) > max_entries:
        raise ArchiveError(f"в архиве слишком много файлов (больше {max_entries})")

    total_uncompressed = 0
    total_compressed = 0
    largest = 0
    seen: set[str] = set()
    for info in infos:
        name = info.filename
        if is_unsafe_name(name):
            raise ArchiveError(f"небезопасное имя файла в архиве: {name[:80]!r}")
        if _entry_mode(info) == 0o120000:
            raise ArchiveError("архив содержит символические ссылки")
        if info.file_size < 0 or info.compress_size < 0:
            raise ArchiveError("некорректные размеры записей архива")
        if not info.is_dir():
            key = name.rstrip("/")
            if key in seen:
                raise ArchiveError(f"архив содержит повторяющиеся имена файлов: {key[:80]!r}")
            seen.add(key)
        total_uncompressed += info.file_size
        total_compressed += info.compress_size
        largest = max(largest, info.file_size)

    if total_uncompressed > max_uncompressed:
        raise ArchiveError(
            f"распакованный размер архива ({format_size(total_uncompressed)}) превышает лимит "
            f"{format_size(max_uncompressed)}"
        )
    if total_compressed > 0 and total_uncompressed / total_compressed > MAX_ZIP_RATIO:
        raise ArchiveError(
            f"подозрительный коэффициент сжатия архива ({total_uncompressed / total_compressed:.0f}:1) — "
            "похоже на zip bomb"
        )
    return ZipSummary(len(infos), total_uncompressed, total_compressed, largest)


def extract_zip(path: Path, dest: Path, *, max_files: int, max_bytes: int) -> dict[str, FileEntry]:
    """Распаковывает архив в ``dest`` и возвращает карту «относительный путь → файл»."""
    inspect_zip(path, max_entries=max_files, max_uncompressed=max_bytes)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    files: dict[str, FileEntry] = {}
    written = 0
    try:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                if "\\" in name:
                    raise ArchiveError(f"недопустимое имя файла в архиве: {name[:80]!r}")
                mode = _entry_mode(info)
                if mode not in {0, 0o100000}:
                    raise ArchiveError(f"архив содержит не обычный файл: {name[:80]!r}")
                target = (root / name).resolve()
                if root not in target.parents:
                    raise ArchiveError(f"небезопасное имя файла в архиве: {name[:80]!r}")
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    size = 0
                    with archive.open(info) as source, target.open("xb") as sink:
                        while chunk := source.read(CHUNK):
                            size += len(chunk)
                            written += len(chunk)
                            if written > max_bytes:
                                raise ArchiveError(
                                    f"распакованный размер превышает лимит {format_size(max_bytes)}"
                                )
                            sink.write(chunk)
                except FileExistsError as exc:
                    raise ArchiveError(f"конфликт имён в архиве: {name[:80]!r}") from exc
                except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                    raise ArchiveError(f"не удалось распаковать {name[:80]!r}: {exc}") from exc
                files[name] = FileEntry(size=size, date_time=info.date_time)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError(f"не удалось прочитать архив: {exc}") from exc
    return files


def write_zip(
    entries: list[tuple[str, Path, FileEntry]],
    out_path: Path,
    *,
    top_level: str = "",
    store: bool = False,
    compresslevel: int = 6,
) -> int:
    """Собирает воспроизводимый ZIP: отсортированные записи и даты из архива исходников."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prefix = f"{top_level}/" if top_level else ""
    compression = zipfile.ZIP_STORED if store else zipfile.ZIP_DEFLATED
    total = 0
    with zipfile.ZipFile(out_path, "w", compression=compression, compresslevel=compresslevel) as archive:
        for rel, source, entry in sorted(entries, key=lambda item: item[0]):
            info = zipfile.ZipInfo(f"{prefix}{rel}", date_time=entry.date_time)
            info.compress_type = compression
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            with archive.open(info, "w") as sink, source.open("rb") as stream:
                while chunk := stream.read(CHUNK):
                    total += len(chunk)
                    sink.write(chunk)
    return total


def detect_kind(path: Path) -> str:
    """Тип файла по содержимому (расширение не учитывается)."""
    try:
        with path.open("rb") as stream:
            head = stream.read(8)
    except OSError as exc:
        raise ArchiveError(f"не удалось прочитать файл: {exc}") from exc
    if head[:2] == b"MZ":
        return "exe"
    if head == OLE_MAGIC:
        return "msi"
    if head[:4] == ZIP_MAGIC:
        try:
            with zipfile.ZipFile(path) as archive:
                names = set(archive.namelist())
        except (zipfile.BadZipFile, OSError):
            return "corrupt_zip"
        if "AppxMetadata/AppxBundleManifest.xml" in names:
            return "msixbundle"
        if "AppxManifest.xml" in names:
            return "msix"
        return "zip"
    return "unknown"


def validate_package(path: Path, filename: str, *, max_bytes: int, max_files: int) -> str:
    """Проверяет, что результат сборки ARC примет: формат, размер и содержимое."""
    extension = extension_of(filename)
    expected = EXTENSION_TYPES.get(extension)
    if expected is None:
        allowed = ", ".join(sorted(EXTENSION_TYPES))
        raise ArchiveError(f"недопустимое расширение результата {extension or '(нет)'}. Разрешены: {allowed}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ArchiveError(f"не удалось прочитать результат: {exc}") from exc
    if size == 0:
        raise ArchiveError("файл результата пуст")
    if size > max_bytes:
        raise ArchiveError(
            f"результат ({format_size(size)}) превышает лимит сборщика {format_size(max_bytes)}"
        )

    detected = detect_kind(path)
    if detected == "corrupt_zip":
        raise ArchiveError("архив результата повреждён или не является ZIP-файлом")
    if detected != expected:
        raise ArchiveError(
            f"содержимое результата ({KIND_LABELS.get(detected, detected)}) не соответствует "
            f"расширению {extension}"
        )
    if detected in ZIP_KINDS:
        inspect_zip(path, max_entries=max_files, max_uncompressed=MAX_ZIP_UNCOMPRESSED)
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                parts = name.rstrip("/").split("/")
                if any(windows_unsafe_part(part) for part in parts):
                    raise ArchiveError(
                        f"имя файла в архиве не подходит для Windows: {name[:80]!r}. "
                        "Переименуйте файл в исходниках или исключите его."
                    )
    return detected


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Glob для путей: ``*`` не пересекает каталоги, ``**/`` — любое число каталогов."""
    text = pattern.strip().replace("\\", "/")
    parts: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "*":
            if text.startswith("**/", index):
                parts.append("(?:[^/]+/)*")
                index += 3
            elif text.startswith("**", index):
                parts.append(".*")
                index += 2
            else:
                parts.append("[^/]*")
                index += 1
        elif char == "?":
            parts.append("[^/]")
            index += 1
        elif char == "[":
            end = text.find("]", index + 1)
            if end == -1:
                parts.append(re.escape(char))
                index += 1
            else:
                body = text[index + 1 : end].replace("\\", "\\\\")
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                index = end + 1
        else:
            parts.append(re.escape(char))
            index += 1
    return re.compile("(?s:" + "".join(parts) + r")\Z")


def matches_any(path: str, patterns: list[re.Pattern[str]]) -> bool:
    return any(pattern.match(path) for pattern in patterns)


def sha256_file(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def copy_file(source: Path, target: Path, *, max_bytes: int) -> int:
    """Копирует файл потоком, не превышая лимит."""
    target.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with source.open("rb") as stream, target.open("xb") as sink:
        while chunk := stream.read(CHUNK):
            total += len(chunk)
            if total > max_bytes:
                raise ArchiveError(f"результат превышает лимит сборщика {format_size(max_bytes)}")
            sink.write(chunk)
    return total


def free_space(path: Path) -> int:
    """Свободное место на диске, где лежит каталог."""
    probe = path
    while not probe.exists():
        probe = probe.parent
    try:
        stats = os.statvfs(probe)
    except (OSError, AttributeError):
        return 0
    return stats.f_bavail * stats.f_frsize
