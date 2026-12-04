"""Безопасный разбор загруженных пакетов.

Правила:
  * тип файла определяется по содержимому (magic bytes), а не по расширению;
  * загруженные файлы никогда не запускаются и не распаковываются на сервере;
  * ZIP-архивы проверяются по центральному каталогу (без распаковки): число
    записей, суммарный размер, коэффициент сжатия, небезопасные имена.
"""

from __future__ import annotations

import struct
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as DefusedET

from arcverify import inspect_file

# Ограничения для ZIP (защита от zip bomb и чрезмерной распаковки).
MAX_ZIP_ENTRIES = 10_000
MAX_ZIP_UNCOMPRESSED = 8 * 1024 * 1024 * 1024  # 8 ГБ
MAX_ZIP_RATIO = 200
MAX_XML_BYTES = 1_000_000

CONTENT_TYPES = {
    "exe": "application/vnd.microsoft.portable-executable",
    "msi": "application/x-msi",
    "msix": "application/vnd.ms-appx",
    "msixbundle": "application/vnd.ms-appxbundle",
    "zip": "application/zip",
}

# Допустимое расширение -> тип по содержимому.
EXTENSION_TYPES = {
    ".exe": "exe",
    ".msi": "msi",
    ".msix": "msix",
    ".msixbundle": "msixbundle",
    ".zip": "zip",
}

TYPE_LABELS = {
    "exe": "Исполняемый файл Windows (.exe)",
    "msi": "Установщик Windows Installer (.msi)",
    "msix": "Пакет MSIX (.msix)",
    "msixbundle": "Пакет MSIX Bundle (.msixbundle)",
    "zip": "ZIP-архив",
    "unknown": "Неизвестный формат",
}

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class PackageError(ValueError):
    """Файл не прошёл проверку и не может быть принят."""


@dataclass
class ZipReport:
    entries: int
    total_uncompressed: int
    total_compressed: int
    largest_entry: int
    sample: list[str] = field(default_factory=list)

    @property
    def ratio(self) -> float:
        if self.total_compressed <= 0:
            return 0.0
        return self.total_uncompressed / self.total_compressed

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": self.entries,
            "total_uncompressed": self.total_uncompressed,
            "total_compressed": self.total_compressed,
            "largest_entry": self.largest_entry,
            "ratio": round(self.ratio, 2),
            "sample": self.sample,
        }


@dataclass
class PackageMetadata:
    detected: str
    fields: dict[str, str] = field(default_factory=dict)
    signature: dict[str, Any] = field(default_factory=dict)
    zip_report: ZipReport | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def content_type(self) -> str:
        return CONTENT_TYPES.get(self.detected, "application/octet-stream")

    def to_dict(self) -> dict[str, Any]:
        return {
            "detected": self.detected,
            "fields": self.fields,
            "signature": self.signature,
            "zip": self.zip_report.to_dict() if self.zip_report else None,
            "warnings": self.warnings,
        }


def detect_kind(path: Path) -> str:
    """Определяет тип по содержимому. Расширение не учитывается."""
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
    except OSError as exc:
        raise PackageError(f"Не удалось прочитать файл: {exc}") from exc

    if head[:2] == b"MZ":
        return "exe"
    if head == OLE_MAGIC:
        return "msi"
    if head[:4] == b"PK\x03\x04":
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


def validate_package_file(path: Path, filename: str, allowed_extensions: tuple[str, ...]) -> str:
    """Проверяет, что содержимое соответствует расширению и формат допустим.

    Возвращает определённый тип. Бросает ``PackageError`` при несоответствии.
    """
    ext = _extension(filename)
    if ext not in allowed_extensions:
        allowed = ", ".join(allowed_extensions)
        raise PackageError(f"Недопустимый формат файла. Разрешены: {allowed}")
    detected = detect_kind(path)
    expected = EXTENSION_TYPES.get(ext)
    if detected == "corrupt_zip":
        if expected == "zip":
            raise PackageError("Архив повреждён или не является ZIP-файлом")
        raise PackageError(f"Содержимое файла не соответствует расширению {ext}")
    if detected == "unknown":
        raise PackageError("Содержимое файла не соответствует ни одному поддерживаемому формату")
    if expected is not None and detected != expected:
        raise PackageError(
            f"Содержимое файла ({TYPE_LABELS.get(detected, detected)}) не соответствует расширению {ext}"
        )
    if detected in {"zip", "msix", "msixbundle"}:
        inspect_zip(path)  # проверка на zip bomb и небезопасные имена
    return detected


def inspect_zip(path: Path) -> ZipReport:
    """Проверяет ZIP по центральному каталогу (без распаковки)."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, OSError) as exc:
        raise PackageError("Архив повреждён или не является ZIP-файлом") from exc

    if len(infos) > MAX_ZIP_ENTRIES:
        raise PackageError(f"В архиве слишком много файлов (больше {MAX_ZIP_ENTRIES})")

    total_uncompressed = 0
    total_compressed = 0
    largest = 0
    sample: list[str] = []
    for info in infos:
        name = info.filename
        if _unsafe_zip_name(name):
            raise PackageError(f"Небезопасное имя файла в архиве: {name[:80]!r}")
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise PackageError("Архив содержит символические ссылки")
        if info.file_size < 0 or info.compress_size < 0:
            raise PackageError("Некорректные размеры записей архива")
        total_uncompressed += info.file_size
        total_compressed += info.compress_size
        largest = max(largest, info.file_size)
        if len(sample) < 12:
            sample.append(name[:120])

    if total_uncompressed > MAX_ZIP_UNCOMPRESSED:
        raise PackageError("Суммарный распакованный размер архива превышает допустимый предел")
    if total_compressed > 0 and total_uncompressed / total_compressed > MAX_ZIP_RATIO:
        raise PackageError("Подозрительный коэффициент сжатия архива (возможна zip bomb). Файл отклонён.")
    return ZipReport(len(infos), total_uncompressed, total_compressed, largest, sample)


def _unsafe_zip_name(name: str) -> bool:
    if not name or "\x00" in name:
        return True
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("//"):
        return True
    if len(normalized) >= 2 and normalized[1] == ":":
        return True
    return any(part == ".." for part in normalized.split("/"))


def _extension(filename: str) -> str:
    lowered = (filename or "").lower()
    if lowered.endswith(".msixbundle"):
        return ".msixbundle"
    return Path(lowered).suffix


def inspect_package(path: Path, filename: str = "") -> PackageMetadata:
    """Извлекает метаданные пакета. Любые ошибки разбора не блокируют загрузку."""
    path = Path(path)
    detected = detect_kind(path)
    meta = PackageMetadata(detected=detected)

    if detected in {"zip", "msix", "msixbundle"}:
        try:
            meta.zip_report = inspect_zip(path)
        except PackageError as exc:
            meta.warnings.append(str(exc))

    try:
        if detected == "exe":
            meta.fields = _pe_fields(path)
        elif detected == "msi":
            meta.fields = _msi_fields(path)
        elif detected in {"msix", "msixbundle"}:
            meta.fields = _msix_fields(path, detected)
        elif detected == "zip":
            meta.fields = _msix_fields(path, "zip")
    except Exception as exc:  # noqa: BLE001 — разбор метаданных не должен ломать загрузку
        meta.warnings.append(f"Не удалось прочитать метаданные пакета: {type(exc).__name__}")

    signature = inspect_file(path)
    meta.signature = signature.to_dict()
    if not signature.present:
        meta.warnings.append("Цифровая подпись отсутствует.")
    elif signature.verified is False:
        meta.warnings.append("Подпись не прошла проверку.")
    return meta


# --- PE (.exe) ---


def _pe_fields(path: Path) -> dict[str, str]:
    import pefile

    fields: dict[str, str] = {}
    pe = pefile.PE(str(path), fast_load=True)
    try:
        fields["architecture"] = _pe_architecture(pe.FILE_HEADER.Machine)
        try:
            pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        except Exception:  # noqa: BLE001
            return fields
        mapping = {
            "ProductName": "name",
            "FileDescription": "description",
            "CompanyName": "publisher",
            "ProductVersion": "version",
            "FileVersion": "file_version",
            "LegalCopyright": "copyright",
            "OriginalFilename": "original_filename",
        }
        for group in getattr(pe, "FileInfo", []) or []:
            for entry in group:
                if getattr(entry, "Key", b"") != b"StringFileInfo":
                    continue
                for table in entry.StringTable:
                    for raw_key, raw_value in table.entries.items():
                        key = (
                            raw_key.decode("utf-8", "replace") if isinstance(raw_key, bytes) else str(raw_key)
                        )
                        value = (
                            raw_value.decode("utf-8", "replace")
                            if isinstance(raw_value, bytes)
                            else str(raw_value)
                        )
                        target = mapping.get(key)
                        if target and value.strip():
                            fields.setdefault(target, value.strip()[:300])
    finally:
        pe.close()
    return fields


def _pe_architecture(machine: int) -> str:
    return {0x8664: "x64", 0x014C: "x86", 0xAA64: "arm64", 0xA641: "arm64"}.get(machine, "")


# --- MSI ---


def msi_decode_stream_name(name: str) -> str:
    """Обратное преобразование имён потоков MSI (таблицы кодируются как 0x3800/0x4800 + символ)."""
    out: list[str] = []
    for ch in name:
        code = ord(ch)
        if 0x3830 <= code <= 0x3839:
            out.append(chr(code - 0x3800))
        elif 0x4841 <= code <= 0x48FF:
            out.append(chr(code - 0x4800))
        else:
            out.append(ch)
    return "".join(out)


def decode_string_pool(pool: bytes, data: bytes) -> list[str | None]:
    """Декодирует таблицу строк MSI.

    ``_StringPool`` — массив записей (uint16 размер в байтах, uint16 счётчик ссылок).
    Индекс 0 — null, индекс 1 — пустая строка, далее — строки из ``_StringData``.
    """
    count = len(pool) // 4
    strings: list[str | None] = [None]
    offset = 0
    for index in range(1, count):
        size, _refs = struct.unpack_from("<HH", pool, index * 4)
        raw = data[offset : offset + size]
        offset += size
        chars: list[int] = []
        for pos in range(0, len(raw) - 1, 2):
            code = raw[pos] | (raw[pos + 1] << 8)
            if code == 0:
                break
            chars.append(code)
        strings.append("".join(chr(c) for c in chars) if index >= 2 else "")
    return strings


def parse_property_table(raw: bytes, strings: list[str | None], ref_width: int) -> dict[str, str]:
    """Разбирает таблицу Property MSI (поток начинается с 4 байт размера строки)."""
    if len(raw) < 4:
        return {}
    (row_size,) = struct.unpack_from("<I", raw, 0)
    if row_size != 2 * ref_width:
        return {}
    result: dict[str, str] = {}
    offset = 4
    while offset + row_size <= len(raw):
        key = int.from_bytes(raw[offset : offset + ref_width], "little")
        value = int.from_bytes(raw[offset + ref_width : offset + 2 * ref_width], "little")
        offset += row_size
        if key >= len(strings) or value >= len(strings):
            continue
        name = strings[key]
        val = strings[value]
        if name and val is not None:
            result[name] = val
    return result


def _msi_fields(path: Path) -> dict[str, str]:
    import olefile

    fields: dict[str, str] = {}
    with olefile.OleFileIO(str(path)) as ole:  # type: ignore[attr-defined]
        if not (ole.exists("_StringPool") and ole.exists("_StringData")):
            return fields
        pool = ole.openstream("_StringPool").read()
        data = ole.openstream("_StringData").read()
        stream_name = _find_msi_table(ole, "Property")
        if stream_name is None:
            return fields
        table = ole.openstream(stream_name).read()

    strings = decode_string_pool(pool, data)
    ref_width = 2 if len(strings) <= 0x10000 else 3
    props = parse_property_table(table, strings, ref_width)
    mapping = {
        "ProductName": "name",
        "Manufacturer": "publisher",
        "ProductVersion": "version",
        "ProductCode": "product_code",
        "UpgradeCode": "upgrade_code",
        "ARPCOMMENTS": "description",
    }
    for key, target in mapping.items():
        value = props.get(key, "").strip()
        if value:
            fields[target] = value[:300]
    return fields


def _find_msi_table(ole, table: str) -> str | None:  # type: ignore[no-untyped-def]
    """Ищет поток таблицы MSI по имени (с учётом кодировки имён потоков)."""
    wanted = table.lower()
    try:
        entries = ole.listdir(streams=True, storages=False)
    except Exception:  # noqa: BLE001
        entries = []
    for parts in entries:
        raw_name = "/".join(parts)
        for candidate in (raw_name, raw_name.lstrip("!")):
            if msi_decode_stream_name(candidate).lower() == wanted and ole.exists(raw_name):
                return raw_name
    for candidate in (table, "!" + table):
        if ole.exists(candidate):
            return candidate
    return None


# --- MSIX / AppxManifest ---


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _iter_by_name(element, name: str):  # type: ignore[no-untyped-def]
    for child in element.iter():
        if _local_name(child.tag) == name:
            yield child


def _first_text(element, name: str) -> str:  # type: ignore[no-untyped-def]
    for child in _iter_by_name(element, name):
        text = (child.text or "").strip()
        if text:
            return text[:300]
    return ""


def _msix_fields(path: Path, detected: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        if detected == "msixbundle" or "AppxMetadata/AppxBundleManifest.xml" in names:
            entry = "AppxMetadata/AppxBundleManifest.xml"
        elif "AppxManifest.xml" in names:
            entry = "AppxManifest.xml"
        else:
            return fields
        if archive.getinfo(entry).file_size > MAX_XML_BYTES:
            raise PackageError("Манифест пакета слишком большой")
        root = DefusedET.fromstring(archive.read(entry))

    identity = next(_iter_by_name(root, "Identity"), None)
    if identity is not None:
        for attr, target in (
            ("Name", "package_name"),
            ("Publisher", "publisher_id"),
            ("Version", "version"),
            ("ProcessorArchitecture", "architecture"),
        ):
            value = (identity.get(attr) or "").strip()
            if value:
                fields[target] = value[:300]
    display = _first_text(root, "DisplayName")
    if display and not display.startswith("ms-resource:"):
        fields["name"] = display
    publisher_display = _first_text(root, "PublisherDisplayName")
    if publisher_display and not publisher_display.startswith("ms-resource:"):
        fields["publisher"] = publisher_display
    description = _first_text(root, "Description")
    if description and not description.startswith("ms-resource:"):
        fields["description"] = description
    return fields
