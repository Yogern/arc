"""Анализ загружаемых Windows-пакетов: безопасный разбор метаданных и проверки."""

from arc.packages.inspect import (
    PackageError,
    PackageMetadata,
    detect_kind,
    inspect_package,
    validate_package_file,
)

__all__ = [
    "PackageError",
    "PackageMetadata",
    "detect_kind",
    "inspect_package",
    "validate_package_file",
]
