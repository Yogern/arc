"""Адаптеры антивирусного сканирования.

Сканер подключается явно (``AV_SCANNER``). Если он не настроен, ARC не показывает
статус «проверено антивирусом» — только «антивирус не настроен».
"""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass
from pathlib import Path

from arc.config import Settings
from arc.constants import AvStatus

_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class ScanResult:
    status: AvStatus
    scanner: str
    detail: str = ""


class ScannerError(RuntimeError):
    pass


class ClamAvScanner:
    """Сканер ClamAV по протоколу clamd (команда INSTREAM, без демона на Python)."""

    name = "clamav"

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def scan(self, path: Path) -> ScanResult:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(b"zINSTREAM\0")
                with path.open("rb") as fh:
                    while True:
                        chunk = fh.read(_CHUNK)
                        if not chunk:
                            break
                        sock.sendall(struct.pack(">I", len(chunk)))
                        sock.sendall(chunk)
                sock.sendall(struct.pack(">I", 0))
                response = b""
                while b"\0" not in response:
                    part = sock.recv(4096)
                    if not part:
                        break
                    response += part
        except (TimeoutError, OSError) as exc:
            raise ScannerError(f"Сканер недоступен: {exc}") from exc

        text = response.split(b"\0", 1)[0].decode("utf-8", "replace").strip()
        if text.endswith("OK"):
            return ScanResult(AvStatus.CLEAN, self.name, text[:300])
        if text.endswith("FOUND"):
            return ScanResult(AvStatus.INFECTED, self.name, text[:300])
        raise ScannerError(f"Неожиданный ответ сканера: {text[:200]}")


def build_scanner(settings: Settings) -> ClamAvScanner | None:
    if settings.av_scanner == "clamav":
        return ClamAvScanner(settings.clamav_host, settings.clamav_port, settings.clamav_timeout_seconds)
    return None


def scan_file(path: Path, settings: Settings) -> ScanResult:
    scanner = build_scanner(settings)
    if scanner is None:
        return ScanResult(AvStatus.NOT_CONFIGURED, "none", "Антивирусный сканер не настроен")
    try:
        return scanner.scan(path)
    except ScannerError as exc:
        return ScanResult(AvStatus.ERROR, scanner.name, str(exc)[:300])
