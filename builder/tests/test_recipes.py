"""Рецепты сборки: манифест, выбор файлов, сценарии в песочнице."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from arcbuilder.archive import FileEntry
from arcbuilder.recipes import (
    MANIFEST_NAME,
    BuildContext,
    BuildError,
    check_result_filename,
    load_manifest,
    run_recipe,
    select_files,
)

DATE = (2026, 1, 2, 3, 4, 6)


def make_context(tmp_path: Path, files: dict[str, bytes], result_filename: str = "App.zip", **options):
    source = tmp_path / "src"
    source.mkdir(parents=True, exist_ok=True)
    entries: dict[str, FileEntry] = {}
    for name, data in files.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        entries[name] = FileEntry(size=len(data), date_time=DATE)
    log: list[str] = []
    context = BuildContext(
        work_dir=tmp_path,
        source_dir=source,
        out_dir=tmp_path / "out",
        tmp_dir=tmp_path / "tmp",
        result_filename=result_filename,
        files=entries,
        max_result_bytes=options.pop("max_result_bytes", 8 << 20),
        allow_scripts=options.pop("allow_scripts", True),
        script_timeout=options.pop("script_timeout", 30.0),
        script_memory_bytes=options.pop("script_memory_bytes", 512 << 20),
        build_id="b1",
        app_slug="demo",
        app_name="Демо",
        version="1.0",
        log=log.append,
    )
    assert not options, f"неизвестные параметры: {sorted(options)}"
    return context, log


def manifest(**fields: object) -> bytes:
    return json.dumps(fields, ensure_ascii=False).encode("utf-8")


def script(body: str) -> bytes:
    return ("import os, sys\n" + body).encode("utf-8")


@pytest.mark.parametrize("name", ["App.zip", "app.exe", "Setup.msi", "Bundle.msixbundle", "App (x64).zip"])
def test_result_filename_valid(name: str) -> None:
    assert check_result_filename(f"  {name} ") == name


@pytest.mark.parametrize(
    "name", ["", "   ", "app.tar.gz", "app", "../app.zip", "dir/app.zip", "con.zip", 'a"b.zip']
)
def test_result_filename_invalid(name: str) -> None:
    with pytest.raises(BuildError):
        check_result_filename(name)


def test_manifest_defaults_and_errors(tmp_path: Path) -> None:
    assert load_manifest(tmp_path) == load_manifest(tmp_path)  # отсутствие файла — значения по умолчанию
    default = load_manifest(tmp_path)
    assert default.recipe == "auto"
    assert default.include == ("**",)
    assert default.exclude == ()
    assert default.script == "build.py"
    assert default.compress == "deflate"

    (tmp_path / MANIFEST_NAME).write_bytes(
        manifest(
            recipe="zip",
            include=["app/**", "readme.md"],
            exclude=["**/*.tmp"],
            top_level="Demo-1.0",
            compress="store",
            entry="",
            script="tools/build.py",
        )
    )
    loaded = load_manifest(tmp_path)
    assert loaded.recipe == "zip"
    assert loaded.include == ("app/**", "readme.md")
    assert loaded.exclude == ("**/*.tmp",)
    assert loaded.top_level == "Demo-1.0"
    assert loaded.compress == "store"
    assert loaded.script == "tools/build.py"

    for bad, message in [
        (b"{not json", "прочитать"),
        (b"[1, 2]", "объект JSON"),
        (manifest(recipe="compile"), "неизвестный рецепт"),
        (manifest(compress="lzma"), "compress"),
        (manifest(unknown=1), "неизвестные поля"),
        (manifest(include="app/**"), "include"),
        (manifest(include=["../x"]), "include"),
        (manifest(entry="../x.exe"), "entry"),
        (manifest(script="/abs.py"), "script"),
        (manifest(top_level="a/b"), "top_level"),
        (manifest(top_level="con"), "top_level"),
        (manifest(entry=5), "entry"),
    ]:
        (tmp_path / MANIFEST_NAME).write_bytes(bad)
        with pytest.raises(BuildError, match=message):
            load_manifest(tmp_path)

    (tmp_path / MANIFEST_NAME).write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(BuildError, match="больше"):
        load_manifest(tmp_path)


def test_select_files_skips_manifest_and_junk(tmp_path: Path) -> None:
    context, _ = make_context(
        tmp_path,
        {
            MANIFEST_NAME: manifest(recipe="zip", exclude=["**/*.log"]),
            "app/main.py": b"print(1)",
            "app/debug.log": b"log",
            "readme.md": b"readme",
            ".git/config": b"[core]",
            "app/__pycache__/main.pyc": b"\0",
            "Thumbs.db": b"\0",
        },
    )
    selected = select_files(context, load_manifest(context.source_dir))
    assert selected == ["app/main.py", "readme.md"]


def test_auto_recipe_single_file(tmp_path: Path) -> None:
    context, log = make_context(tmp_path, {"app.exe": b"MZ" + b"\0" * 100}, result_filename="Demo.exe")
    assert run_recipe(context) == "file"
    assert context.out_path.read_bytes().startswith(b"MZ")
    assert any("app.exe" in line for line in log)


def test_auto_recipe_several_files_to_zip(tmp_path: Path) -> None:
    context, _ = make_context(tmp_path, {"app/main.py": b"print(1)", "readme.md": b"readme"})
    assert run_recipe(context) == "zip"
    with zipfile.ZipFile(context.out_path) as package:
        assert package.namelist() == ["app/main.py", "readme.md"]


def test_auto_recipe_rejects_ambiguous_result(tmp_path: Path) -> None:
    context, _ = make_context(tmp_path, {"a.exe": b"MZ", "b.exe": b"MZ"}, result_filename="Demo.exe")
    with pytest.raises(BuildError, match="ровно один файл"):
        run_recipe(context)
    empty, _ = make_context(tmp_path / "empty", {MANIFEST_NAME: manifest(recipe="auto")})
    with pytest.raises(BuildError, match="нет файлов"):
        run_recipe(empty)


def test_file_recipe(tmp_path: Path) -> None:
    context, _ = make_context(
        tmp_path,
        {
            MANIFEST_NAME: manifest(recipe="file", entry="bin/tool.exe"),
            "bin/tool.exe": b"MZ",
            "src/x.py": b"x",
        },
        result_filename="Demo.exe",
    )
    assert run_recipe(context) == "file"
    assert context.out_path.read_bytes() == b"MZ"

    missing, _ = make_context(
        tmp_path / "missing",
        {MANIFEST_NAME: manifest(recipe="file", entry="bin/other.exe"), "bin/tool.exe": b"MZ"},
        result_filename="Demo.exe",
    )
    with pytest.raises(BuildError, match="не найден"):
        run_recipe(missing)

    ambiguous, _ = make_context(
        tmp_path / "ambiguous",
        {MANIFEST_NAME: manifest(recipe="file"), "a.exe": b"MZ", "b.exe": b"MZ"},
        result_filename="Demo.exe",
    )
    with pytest.raises(BuildError, match="entry"):
        run_recipe(ambiguous)


def test_zip_recipe_options(tmp_path: Path) -> None:
    context, log = make_context(
        tmp_path,
        {
            MANIFEST_NAME: manifest(
                recipe="zip",
                include=["app/**"],
                exclude=["**/*.tmp"],
                top_level="Demo-1.0",
                compress="store",
            ),
            "app/main.py": b"print(1)",
            "app/cache.tmp": b"tmp",
            "readme.md": b"readme",
        },
    )
    assert run_recipe(context) == "zip"
    with zipfile.ZipFile(context.out_path) as package:
        assert package.namelist() == ["Demo-1.0/app/main.py"]
        assert package.getinfo("Demo-1.0/app/main.py").compress_type == zipfile.ZIP_STORED
    assert any("Упаковано файлов: 1" in line for line in log)

    nothing, _ = make_context(tmp_path / "none", {MANIFEST_NAME: manifest(recipe="zip", include=["docs/**"])})
    with pytest.raises(BuildError, match="нет файлов для упаковки"):
        run_recipe(nothing)


def test_result_size_limit(tmp_path: Path) -> None:
    context, _ = make_context(
        tmp_path, {"app.exe": b"MZ" + b"\0" * 4096}, result_filename="Demo.exe", max_result_bytes=1024
    )
    with pytest.raises(BuildError, match="лимит"):
        run_recipe(context)


def test_script_recipe_success(tmp_path: Path) -> None:
    context, log = make_context(
        tmp_path,
        {
            MANIFEST_NAME: manifest(recipe="script"),
            "build.py": script(
                "print('сборка', os.environ['ARC_VERSION'], os.environ['ARC_APP_SLUG'])\n"
                "with open(os.environ['ARC_RESULT'], 'wb') as stream:\n"
                "    stream.write(b'MZ' + b'\\0' * 64)\n"
            ),
        },
        result_filename="Demo.exe",
    )
    assert run_recipe(context) == "script"
    assert context.out_path.read_bytes().startswith(b"MZ")
    assert "сборка 1.0 demo" in log


def test_script_can_use_job_directories_only(tmp_path: Path) -> None:
    context, _ = make_context(
        tmp_path,
        {
            MANIFEST_NAME: manifest(recipe="script"),
            "build.py": script(
                "with open(os.path.join(os.environ['ARC_TMP_DIR'], 'note.txt'), 'w') as stream:\n"
                "    stream.write('ok')\n"
                "with open(os.environ['ARC_RESULT'], 'wb') as stream:\n"
                "    stream.write(b'MZ')\n"
            ),
        },
        result_filename="Demo.exe",
    )
    assert run_recipe(context) == "script"
    assert (tmp_path / "tmp" / "note.txt").read_text() == "ok"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("import subprocess\nsubprocess.run(['/bin/true'])\n", "операция запрещена"),
        ("import socket\nsocket.socket()\n", "операция запрещена"),
        ("import ctypes\nctypes.CDLL(None)\n", "операция запрещена"),
        ("open('/tmp/arc-builder-escape.txt', 'w').write('x')\n", "запись запрещена"),
        ("os.listdir('/home')\n", "чтение запрещена"),
        ("print('ошибка компиляции')\nsys.exit(2)\n", "кодом 2"),
        ("print('забыл результат')\n", "не создал файл результата"),
        ("raise ValueError('сломалось')\n", "кодом 1"),
    ],
)
def test_script_failures(tmp_path: Path, body: str, message: str) -> None:
    context, _ = make_context(
        tmp_path,
        {MANIFEST_NAME: manifest(recipe="script"), "build.py": script(body)},
        result_filename="Demo.exe",
    )
    with pytest.raises(BuildError, match=message):
        run_recipe(context)
    assert not Path("/tmp/arc-builder-escape.txt").exists()


def test_script_timeout(tmp_path: Path) -> None:
    context, _ = make_context(
        tmp_path,
        {MANIFEST_NAME: manifest(recipe="script"), "build.py": script("import time\ntime.sleep(60)\n")},
        result_filename="Demo.exe",
        script_timeout=1.0,
    )
    with pytest.raises(BuildError, match="не завершился"):
        run_recipe(context)


def test_script_disabled(tmp_path: Path) -> None:
    context, _ = make_context(
        tmp_path,
        {MANIFEST_NAME: manifest(recipe="script"), "build.py": script("pass\n")},
        result_filename="Demo.exe",
        allow_scripts=False,
    )
    with pytest.raises(BuildError, match="отключён"):
        run_recipe(context)


def test_script_missing(tmp_path: Path) -> None:
    context, _ = make_context(
        tmp_path,
        {MANIFEST_NAME: manifest(recipe="script", script="tools/make.py")},
        result_filename="Demo.exe",
    )
    with pytest.raises(BuildError, match="не найден"):
        run_recipe(context)
