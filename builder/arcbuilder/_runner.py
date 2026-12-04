#!/usr/bin/env python3
"""Запуск сценария сборки в ограниченном окружении.

Сборщик запускает этот файл отдельным процессом::

    python -I -B -X utf8 _runner.py <config.json>

Изолированный режим (``-I``) убирает переменные ``PYTHON*`` и пользовательские
пакеты, поэтому сценарий видит только стандартную библиотеку. Ограничения:

* лимит памяти, времени CPU и размера файла (``resource``);
* запрет процессов, сети и системных вызовов смены прав;
* запись — только в рабочие каталоги задания, чтение — только из рабочих
  каталогов и системных путей Python.

Это защита от ошибок и случайного вреда, а не от злоумышленника: сценарий
пишет администратор ARC, у которого и так есть доступ к консоли сборщика.
"""

from __future__ import annotations

import json
import os
import runpy
import sys

BLOCKED_PREFIXES = (
    "subprocess.",
    "os.system",
    "os.exec",
    "os.fork",
    "os.posix_spawn",
    "os.spawn",
    "os.kill",
    "os.startfile",
    "os.chroot",
    "os.setuid",
    "os.setgid",
    "os.setreuid",
    "os.setregid",
    "os.setresuid",
    "os.setresgid",
    "os.setgroups",
    "os.initgroups",
    "pty.",
    "socket.",
    "urllib.",
    "http.client.",
    "ftplib.",
    "smtplib.",
    "telnetlib.",
    "imaplib.",
    "poplib.",
    "ctypes.",
    "syslog.",
    "webbrowser.",
    "resource.setrlimit",
)
WRITE_EVENTS = frozenset(
    {
        "os.mkdir",
        "os.rmdir",
        "os.remove",
        "os.unlink",
        "os.truncate",
        "os.chmod",
        "os.chown",
        "os.utime",
        "os.mknod",
        "os.mkfifo",
        "os.chdir",
    }
)
PAIR_EVENTS = frozenset({"os.rename", "os.replace", "os.link", "os.symlink"})
READ_EVENTS = frozenset({"os.listdir", "os.scandir", "os.readlink", "glob.glob", "glob.iglob"})
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class SandboxViolation(PermissionError):
    """Операция запрещена ограничениями сборщика."""


def _real(path: object) -> str | None:
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    if not isinstance(path, str):
        return None
    return os.path.realpath(path)


def _inside(path: str, roots: list[str]) -> bool:
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)


class Sandbox:
    def __init__(self, read_roots: list[str], write_roots: list[str]) -> None:
        self.read_roots = read_roots
        self.write_roots = write_roots

    def _check(self, event: str, path: object, roots: list[str], action: str) -> None:
        real = _real(path)
        if real is None or not _inside(real, roots):
            shown = path if isinstance(path, str) else str(path)
            raise SandboxViolation(f"{action} запрещена: {event} {shown[:200]}")

    def hook(self, event: str, args: tuple) -> None:
        if event.startswith(BLOCKED_PREFIXES):
            raise SandboxViolation(f"операция запрещена: {event}")
        if event == "open":
            path, mode, flags = (list(args) + [None, None, None])[:3]
            if isinstance(path, int):
                if path not in (0, 1, 2):
                    raise SandboxViolation("операция запрещена: open по дескриптору")
                return
            writing = (
                any(char in mode for char in "wax+")
                if isinstance(mode, str)
                else bool((flags or 0) & WRITE_FLAGS)
            )
            if writing:
                self._check(event, path, self.write_roots, "запись")
            else:
                self._check(event, path, self.read_roots, "чтение")
        elif event in WRITE_EVENTS:
            self._check(event, args[0] if args else None, self.write_roots, "запись")
        elif event in PAIR_EVENTS:
            self._check(event, args[0] if args else None, self.write_roots, "запись")
            self._check(event, args[1] if len(args) > 1 else None, self.write_roots, "запись")
        elif event in READ_EVENTS:
            self._check(event, args[0] if args else None, self.read_roots, "чтение")


def _apply_limits(config: dict) -> None:
    try:
        import resource
    except ImportError:  # pragma: no cover - не Linux
        return
    for name, value in (
        ("RLIMIT_AS", config.get("memory_bytes")),
        ("RLIMIT_CPU", config.get("cpu_seconds")),
        ("RLIMIT_FSIZE", config.get("file_size_bytes")),
        ("RLIMIT_CORE", 0),
    ):
        limit = getattr(resource, name, None)
        if limit is None or not isinstance(value, int) or value <= 0:
            continue
        try:
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError):
            continue


def main() -> int:
    if len(sys.argv) != 2:
        print("использование: python -I _runner.py <config.json>", file=sys.stderr)
        return 64
    with open(sys.argv[1], encoding="utf-8") as stream:
        config = json.load(stream)

    work = os.path.realpath(config["work_dir"])
    out = os.path.realpath(config["out_dir"])
    tmp = os.path.realpath(config["tmp_dir"])
    result = os.path.realpath(config["result_path"])
    script = os.path.realpath(os.path.join(work, config["script"]))
    if not _inside(script, [work]) or not os.path.isfile(script):
        print(f"сценарий не найден: {config['script']}", file=sys.stderr)
        return 66

    write_roots = [work, out, tmp]
    read_roots = write_roots + [
        os.path.realpath(sys.prefix),
        os.path.realpath(sys.base_prefix),
        "/usr",
        "/lib",
        "/lib64",
        "/etc",
        "/dev",
        "/proc/self",
        "/proc/cpuinfo",
        "/proc/meminfo",
        "/proc/stat",
        "/proc/version",
        "/proc/uptime",
        "/proc/loadavg",
    ]
    os.environ["ARC_RESULT"] = result
    _apply_limits(config)
    sys.addaudithook(Sandbox(read_roots, write_roots).hook)

    os.chdir(work)
    sys.path.insert(0, work)
    sys.argv = [script]
    try:
        runpy.run_path(script, run_name="__main__")
    except SandboxViolation as exc:
        print(f"Сценарий сборки остановлен: {exc}", file=sys.stderr)
        return 3
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(code, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
