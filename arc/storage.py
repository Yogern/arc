"""Файловое хранилище ARC.

Структура каталогов (все внутри ``STORAGE_DIR``):

* ``quarantine/`` — загруженные файлы до проверки и публикации (не раздаются);
* ``public/``     — опубликованные пакеты (раздаются по неизменяемым URL);
* ``assets/``     — иконки и скриншоты (раздаются);
* ``sources/``    — архивы исходников для CI (не раздаются);
* ``backups/``    — локальные резервные копии (не раздаются);
* ``tmp/``        — временные файлы.

Публичные и приватные данные разделены. Любой путь проверяется на выход за
пределы корня (path traversal).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

FORBIDDEN_FILENAME_CHARS = '<>:"/\\|?*\0'
MAX_FILENAME_LENGTH = 120
_HASH_CHUNK = 1024 * 1024


class StorageError(Exception):
    pass


class UnsafePath(StorageError):
    pass


class UploadTooLarge(StorageError):
    pass


class InsufficientStorage(StorageError):
    pass


@dataclass(frozen=True)
class Usage:
    used_bytes: int
    file_count: int
    free_bytes: int
    quota_bytes: int

    @property
    def quota_exceeded(self) -> bool:
        return self.quota_bytes > 0 and self.used_bytes >= self.quota_bytes


def sanitize_filename(name: str, fallback: str = "file") -> str:
    """Очищает имя файла: без каталогов, управляющих символов и опасных расширений.

    Буквы любых алфавитов (кириллица, пробелы, скобки) сохраняются: имена файлов
    пользователей не должны превращаться в «_». Убираются только символы, которые
    нельзя использовать в имени файла Windows, и управляющие символы.
    """
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = unicodedata.normalize("NFKC", name)
    name = "".join(
        "_" if (ch in FORBIDDEN_FILENAME_CHARS or unicodedata.category(ch).startswith("C")) else ch
        for ch in name
    )
    name = name.strip().strip("._")
    if not name or name in {".", ".."}:
        name = fallback
    if len(name) > MAX_FILENAME_LENGTH:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 10:
            stem = stem[: MAX_FILENAME_LENGTH - len(ext) - 1]
            name = f"{stem}.{ext}"
        else:
            name = name[:MAX_FILENAME_LENGTH]
    return name


def file_extension(name: str) -> str:
    """Возвращает расширение в нижнем регистре (``.msixbundle`` распознаётся целиком)."""
    lowered = (name or "").lower()
    for compound in (".msixbundle", ".tar.gz"):
        if lowered.endswith(compound):
            return compound
    return PurePosixPath(lowered).suffix


class HashingWriter:
    """Потоковая запись файла с подсчётом SHA-256 и контролем размера."""

    def __init__(self, path: Path, max_bytes: int, *, exclusive: bool = True) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self._hash = hashlib.sha256()
        self._size = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if exclusive:
            flags |= os.O_EXCL
        fd = os.open(path, flags, 0o640)
        self._fh = os.fdopen(fd, "wb", buffering=_HASH_CHUNK)

    def write(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._size += len(chunk)
        if self._size > self.max_bytes:
            raise UploadTooLarge(f"Размер файла превышает лимит {self.max_bytes} байт")
        self._hash.update(chunk)
        self._fh.write(chunk)

    @property
    def size(self) -> int:
        return self._size

    def finish(self) -> tuple[str, int]:
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._fh.close()
        return self._hash.hexdigest(), self._size

    def abort(self) -> None:
        with contextlib.suppress(OSError):
            self._fh.close()
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)

    def __enter__(self) -> HashingWriter:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        if exc_type is not None:
            self.abort()


class Storage:
    def __init__(self, root: Path, quota_bytes: int = 0) -> None:
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        self.root = self.root.resolve()
        self.quota_bytes = quota_bytes
        self._usage_cache: tuple[float, Usage] | None = None
        for name in ("quarantine", "public", "assets", "sources", "backups", "files", "tmp"):
            (self.root / name).mkdir(exist_ok=True)
        for name in ("quarantine", "sources", "backups", "tmp"):
            with contextlib.suppress(OSError):
                os.chmod(self.root / name, 0o750)

    # --- Пути ---

    def path(self, key: str) -> Path:
        """Возвращает абсолютный путь по ключу, отклоняя выход за пределы корня."""
        if not key or "\x00" in key:
            raise UnsafePath("Пустой или некорректный ключ")
        parts = PurePosixPath(key).parts
        if not parts:
            raise UnsafePath("Пустой ключ")
        for part in parts:
            if part in {"", ".", ".."} or "/" in part or "\\" in part:
                raise UnsafePath(f"Недопустимый компонент пути: {part!r}")
        candidate = self.root.joinpath(*parts)
        resolved = candidate.resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise UnsafePath("Путь выходит за пределы хранилища")
        return resolved

    @staticmethod
    def is_public_key(key: str) -> bool:
        return key.startswith("public/") or key.startswith("assets/")

    @staticmethod
    def key_for_public(sha256: str, ext: str) -> str:
        return f"public/{sha256[:2]}/{sha256}{ext}"

    @staticmethod
    def key_for_asset(sha256: str, ext: str) -> str:
        return f"assets/{sha256[:2]}/{sha256}{ext}"

    @staticmethod
    def key_for_quarantine(artifact_id: str) -> str:
        return f"quarantine/{artifact_id}"

    @staticmethod
    def key_for_source(artifact_id: str) -> str:
        return f"sources/{artifact_id}"

    @staticmethod
    def key_for_file(file_id: str) -> str:
        return f"files/{file_id}"

    @staticmethod
    def key_for_backup(backup_id: str, filename: str) -> str:
        return f"backups/{backup_id}/{sanitize_filename(filename)}"

    # --- Операции ---

    def exists(self, key: str) -> bool:
        try:
            return self.path(key).is_file()
        except UnsafePath:
            return False

    def size(self, key: str) -> int:
        return self.path(key).stat().st_size

    def remove(self, key: str) -> None:
        try:
            path = self.path(key)
        except UnsafePath:
            return
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)

    def move(self, src_key: str, dst_key: str) -> None:
        src = self.path(src_key)
        dst = self.path(dst_key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)

    def write_bytes(self, key: str, data: bytes) -> None:
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def sha256_of(self, key: str) -> str:
        digest = hashlib.sha256()
        with self.path(key).open("rb") as fh:
            for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def check_space(self, needed_bytes: int, reserve_bytes: int = 64 * 1024 * 1024) -> None:
        """Проверяет свободное место и квоту перед приёмом файла."""
        usage = self.usage(refresh=True)
        if usage.quota_bytes and usage.used_bytes + needed_bytes > usage.quota_bytes:
            raise InsufficientStorage("Превышена квота хранилища")
        if usage.free_bytes < needed_bytes + reserve_bytes:
            raise InsufficientStorage("Недостаточно свободного места на диске")

    def usage(self, refresh: bool = False) -> Usage:
        now = time.monotonic()
        if not refresh and self._usage_cache and now - self._usage_cache[0] < 30:
            return self._usage_cache[1]
        used = 0
        count = 0
        for dirpath, _dirnames, filenames in os.walk(self.root):
            for name in filenames:
                try:
                    used += os.path.getsize(os.path.join(dirpath, name))
                    count += 1
                except OSError:
                    continue
        try:
            free = shutil.disk_usage(self.root).free
        except OSError:
            free = 0
        usage = Usage(used, count, free, self.quota_bytes)
        self._usage_cache = (now, usage)
        return usage

    def invalidate_usage(self) -> None:
        self._usage_cache = None
