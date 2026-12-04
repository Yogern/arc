"""Рецепты сборки: манифест ``arc-build.json`` и способы собрать результат.

Архив исходников, который администратор загружает в ARC, определяет результат
сам: достаточно положить в корень архива файл ``arc-build.json``.

    {"recipe": "zip"}                      — упаковать файлы в ZIP;
    {"recipe": "file", "entry": "app.exe"} — взять один готовый файл;
    {"recipe": "script", "script": "build.py"} — запустить сценарий сборки.

Без манифеста используется ``auto``: один файл в архиве копируется как результат,
несколько файлов упаковываются в ZIP. Компиляция на сборщике не выполняется:
он собирает и проверяет пакет из того, что лежит в архиве.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .archive import (
    EXTENSION_TYPES,
    ZIP_KINDS,
    ArchiveError,
    FileEntry,
    copy_file,
    extension_of,
    glob_to_regex,
    matches_any,
    windows_unsafe_part,
    write_zip,
)
from .util import format_size

MANIFEST_NAME = "arc-build.json"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_RESULT_FILENAME = 160
MAX_LOG_LINES = 200
MAX_LOG_LINE = 500
RECIPES = ("auto", "file", "zip", "script")
COMPRESSION = ("deflate", "store")
MANIFEST_KEYS = ("recipe", "entry", "include", "exclude", "top_level", "script", "compress")
DEFAULT_EXCLUDES = (
    "**/.git/**",
    "**/.svn/**",
    "**/.hg/**",
    "**/.idea/**",
    "**/.vscode/**",
    "**/__pycache__/**",
    "**/*.pyc",
    "**/*.pyo",
    "**/.DS_Store",
    "**/Thumbs.db",
    "**/desktop.ini",
)
RUNNER = Path(__file__).with_name("_runner.py")


class BuildError(RuntimeError):
    """Сборка не удалась. Сообщение попадает в карточку сборки в ARC."""


@dataclass(frozen=True)
class Manifest:
    recipe: str = "auto"
    entry: str = ""
    include: tuple[str, ...] = ("**",)
    exclude: tuple[str, ...] = ()
    top_level: str = ""
    script: str = "build.py"
    compress: str = "deflate"


@dataclass
class BuildContext:
    """Рабочие каталоги задания и ограничения сборщика."""

    work_dir: Path
    source_dir: Path
    out_dir: Path
    tmp_dir: Path
    result_filename: str
    files: dict[str, FileEntry]
    max_result_bytes: int
    allow_scripts: bool
    script_timeout: float
    script_memory_bytes: int
    build_id: str
    app_slug: str
    app_name: str
    version: str
    log: Callable[[str], None]
    cancelled: Callable[[], bool] = lambda: False

    @property
    def out_path(self) -> Path:
        return self.out_dir / self.result_filename


def check_result_filename(name: str) -> str:
    """Имя результата: без путей, управляющих символов и с допустимым расширением."""
    value = (name or "").strip()
    if not value:
        raise BuildError("не указано имя файла результата")
    if len(value) > MAX_RESULT_FILENAME:
        raise BuildError(f"имя результата длиннее {MAX_RESULT_FILENAME} символов")
    if "/" in value or "\\" in value or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise BuildError("имя результата не должно содержать пути и управляющие символы")
    if windows_unsafe_part(value):
        raise BuildError(f"имя результата не подходит для Windows: {value!r}")
    extension = extension_of(value)
    if extension not in EXTENSION_TYPES:
        allowed = ", ".join(sorted(EXTENSION_TYPES))
        raise BuildError(f"недопустимое расширение результата {extension or '(нет)'}. Разрешены: {allowed}")
    return value


def _manifest_error(message: str) -> BuildError:
    return BuildError(f"файл {MANIFEST_NAME}: {message}")


def _string_list(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise _manifest_error(f"поле {key} должно быть списком непустых строк")
    for item in value:
        if ".." in item.replace("\\", "/").split("/"):
            raise _manifest_error(f"поле {key} не должно содержать «..»")
    return tuple(item.strip() for item in value)


def _relative_path(value: str, key: str) -> str:
    path = value.strip().replace("\\", "/")
    if (
        not path
        or path.startswith("/")
        or ".." in path.split("/")
        or any(part == "" for part in path.split("/"))
    ):
        raise _manifest_error(f"поле {key} должно быть относительным путём без «..»")
    return path


def load_manifest(source_dir: Path) -> Manifest:
    """Читает ``arc-build.json`` из корня исходников. Отсутствие файла — значения по умолчанию."""
    path = source_dir / MANIFEST_NAME
    if not path.is_file():
        return Manifest()
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise _manifest_error(f"файл больше {MAX_MANIFEST_BYTES} байт")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise _manifest_error(f"не удалось прочитать: {exc}") from exc
    if not isinstance(data, dict):
        raise _manifest_error("ожидается объект JSON")

    unknown = sorted(set(data) - set(MANIFEST_KEYS))
    if unknown:
        raise _manifest_error(
            f"неизвестные поля: {', '.join(unknown)}. Допустимы: {', '.join(MANIFEST_KEYS)}"
        )

    recipe = data.get("recipe", "auto")
    if recipe not in RECIPES:
        raise _manifest_error(f"неизвестный рецепт {recipe!r}. Доступны: {', '.join(RECIPES)}")
    compress = data.get("compress", "deflate")
    if compress not in COMPRESSION:
        raise _manifest_error(f"поле compress может быть только: {', '.join(COMPRESSION)}")

    entry = data.get("entry", "")
    script = data.get("script", "build.py")
    top_level = data.get("top_level", "")
    if not isinstance(entry, str) or not isinstance(script, str) or not isinstance(top_level, str):
        raise _manifest_error("поля entry, script и top_level должны быть строками")
    if top_level and ("/" in top_level or windows_unsafe_part(top_level) or len(top_level) > 100):
        raise _manifest_error("поле top_level должно быть именем одной папки, подходящим для Windows")

    return Manifest(
        recipe=recipe,
        entry=_relative_path(entry, "entry") if entry else "",
        include=_string_list(data["include"], "include") if "include" in data else ("**",),
        exclude=_string_list(data["exclude"], "exclude") if "exclude" in data else (),
        top_level=top_level.strip(),
        script=_relative_path(script, "script"),
        compress=compress,
    )


def select_files(ctx: BuildContext, manifest: Manifest) -> list[str]:
    """Файлы исходников, которые попадут в результат."""
    include = [glob_to_regex(pattern) for pattern in manifest.include]
    exclude = [glob_to_regex(pattern) for pattern in (*manifest.exclude, *DEFAULT_EXCLUDES)]
    return [
        rel
        for rel in sorted(ctx.files)
        if rel != MANIFEST_NAME and matches_any(rel, include) and not matches_any(rel, exclude)
    ]


def _files_word(count: int) -> str:
    """Склонение слова «файл»: 1 файл, 2 файла, 5 файлов."""
    if count % 10 == 1 and count % 100 != 11:
        return "файл"
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return "файла"
    return "файлов"


def _auto_recipe(ctx: BuildContext, manifest: Manifest) -> str:
    files = select_files(ctx, manifest)
    if not files:
        raise BuildError("в архиве исходников нет файлов для сборки")
    extension = extension_of(ctx.result_filename)
    if len(files) == 1 and extension_of(files[0]) == extension:
        return "file"
    if EXTENSION_TYPES.get(extension) in ZIP_KINDS:
        return "zip"
    raise BuildError(
        f"в архиве {len(files)} {_files_word(len(files))}, а результат — {extension}. "
        f"Для результата {extension} в архиве должен быть ровно один файл {extension}, "
        f"либо укажите рецепт в {MANIFEST_NAME}"
    )


def _build_file(ctx: BuildContext, manifest: Manifest) -> None:
    entry = manifest.entry
    if not entry:
        candidates = [rel for rel in sorted(ctx.files) if rel != MANIFEST_NAME]
        if len(candidates) != 1:
            raise BuildError(
                f"рецепт file требует поле entry в {MANIFEST_NAME}: "
                f"в архиве {len(candidates)} {_files_word(len(candidates))}"
            )
        entry = candidates[0]
    if entry not in ctx.files:
        raise BuildError(f"файл {entry} не найден в архиве исходников")
    size = copy_file(ctx.source_dir / entry, ctx.out_path, max_bytes=ctx.max_result_bytes)
    ctx.log(f"Взят файл {entry} ({format_size(size)})")


def _build_zip(ctx: BuildContext, manifest: Manifest) -> None:
    files = select_files(ctx, manifest)
    if not files:
        raise BuildError("в архиве исходников нет файлов для упаковки")
    entries = [(rel, ctx.source_dir / rel, ctx.files[rel]) for rel in files]
    total = write_zip(
        entries,
        ctx.out_path,
        top_level=manifest.top_level,
        store=manifest.compress == "store",
    )
    ctx.log(f"Упаковано файлов: {len(files)} ({format_size(total)} до сжатия)")


def _terminate(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        process.kill()


def _run_script(ctx: BuildContext, manifest: Manifest) -> None:
    script = manifest.script
    if script not in ctx.files:
        raise BuildError(f"сценарий {script} не найден в архиве исходников")
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    ctx.tmp_dir.mkdir(parents=True, exist_ok=True)
    config_path = ctx.work_dir / "sandbox.json"
    config_path.write_text(
        json.dumps(
            {
                "work_dir": str(ctx.source_dir),
                "out_dir": str(ctx.out_dir),
                "tmp_dir": str(ctx.tmp_dir),
                "result_path": str(ctx.out_path),
                "script": script,
                "memory_bytes": ctx.script_memory_bytes,
                "cpu_seconds": int(ctx.script_timeout) + 5,
                "file_size_bytes": ctx.max_result_bytes,
            }
        ),
        encoding="utf-8",
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(ctx.tmp_dir),
        "TMPDIR": str(ctx.tmp_dir),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "SOURCE_DATE_EPOCH": str(int(time.time())),
        "ARC_BUILD_ID": ctx.build_id,
        "ARC_APP_SLUG": ctx.app_slug,
        "ARC_APP_NAME": ctx.app_name,
        "ARC_VERSION": ctx.version,
        "ARC_RESULT": str(ctx.out_path),
        "ARC_RESULT_FILENAME": ctx.result_filename,
        "ARC_SOURCE_DIR": str(ctx.source_dir),
        "ARC_TMP_DIR": str(ctx.tmp_dir),
    }
    command = [sys.executable, "-I", "-B", "-X", "utf8", str(RUNNER), str(config_path)]
    started = time.monotonic()
    process = subprocess.Popen(
        command,
        cwd=ctx.source_dir,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    lines: deque[str] = deque(maxlen=MAX_LOG_LINES)

    def reader() -> None:
        assert process.stdout is not None
        for raw in process.stdout:
            lines.append(raw.decode("utf-8", "replace").rstrip("\r\n")[:MAX_LOG_LINE])

    thread = threading.Thread(target=reader, name="arc-builder-script", daemon=True)
    thread.start()
    ctx.log(f"Запуск сценария {script} (лимит {ctx.script_timeout:g} с)")
    try:
        while True:
            if ctx.cancelled():
                _terminate(process)
                raise BuildError("сборка остановлена: сборщик выключается")
            try:
                code = process.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() - started > ctx.script_timeout:
                    _terminate(process)
                    raise BuildError(
                        f"сценарий не завершился за {ctx.script_timeout:g} с и был остановлен"
                    ) from None
    finally:
        if process.poll() is None:
            _terminate(process)
        process.wait()
        thread.join(timeout=2.0)
        if process.stdout is not None:
            process.stdout.close()

    for line in lines:
        ctx.log(line)
    elapsed = time.monotonic() - started
    if code != 0:
        tail = lines[-1] if lines else "нет вывода"
        raise BuildError(f"сценарий завершился с кодом {code}: {tail}")
    if not ctx.out_path.is_file():
        raise BuildError(
            f"сценарий не создал файл результата {ctx.result_filename}. "
            "Результат нужно записать в путь из переменной ARC_RESULT."
        )
    ctx.log(f"Сценарий завершился за {elapsed:.1f} с")


def run_recipe(ctx: BuildContext) -> str:
    """Собирает результат в ``ctx.out_path``. Возвращает название использованного рецепта.

    Любая неудача сообщается как ``BuildError``: текст попадает в карточку сборки ARC.
    """
    try:
        manifest = load_manifest(ctx.source_dir)
        recipe = manifest.recipe
        if recipe == "auto":
            recipe = _auto_recipe(ctx, manifest)
        if recipe == "file":
            _build_file(ctx, manifest)
        elif recipe == "zip":
            _build_zip(ctx, manifest)
        elif recipe == "script":
            if not ctx.allow_scripts:
                raise BuildError("рецепт script отключён на сборщике: включите ARC_BUILDER_ALLOW_SCRIPTS=1")
            _run_script(ctx, manifest)
        else:  # pragma: no cover - рецепты проверяются при разборе манифеста
            raise BuildError(f"неизвестный рецепт: {recipe}")
    except ArchiveError as exc:
        raise BuildError(str(exc)) from exc
    return recipe


__all__ = [
    "MANIFEST_NAME",
    "BuildContext",
    "BuildError",
    "Manifest",
    "check_result_filename",
    "load_manifest",
    "run_recipe",
    "select_files",
]
