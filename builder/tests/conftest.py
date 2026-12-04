"""Общие фикстуры тестов ARC Builder.

Тесты используют только стандартную библиотеку, поэтому их можно запускать
отдельным интерпретатором без установки зависимостей основного сервера:

    python -m pytest builder/tests

Запускать их нужно отдельно от ``tests/`` основного сервера: оба набора называют
свой файл ``conftest.py``, и в одном процессе Python они мешают друг другу.
"""

from __future__ import annotations

import email
import hashlib
import json
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

BUILDER_ROOT = Path(__file__).resolve().parents[1]
if str(BUILDER_ROOT) not in sys.path:
    sys.path.insert(0, str(BUILDER_ROOT))

from arcbuilder.config import Config  # noqa: E402 — путь к пакету подготавливается выше

WEBHOOK_SECRET = "test-webhook-secret-" + "x" * 32
ARC_BASE_URL = "https://arc.example.org"
ADMIN_PASSWORD = "test-admin-password"


@pytest.fixture()
def config(tmp_path: Path) -> Config:
    """Конфигурация сборщика с тестовыми лимитами."""
    return Config(
        root=tmp_path,
        host="127.0.0.1",
        port=0,
        webhook_secret=WEBHOOK_SECRET,
        arc_base_url=ARC_BASE_URL,
        public_url="https://build.example.org",
        admin_password=ADMIN_PASSWORD,
        data_dir=tmp_path / "data",
        max_source_bytes=8 << 20,
        max_unpacked_bytes=16 << 20,
        max_result_bytes=16 << 20,
        max_files=1000,
        queue_size=4,
        history_size=20,
        script_timeout=20.0,
        script_memory_bytes=256 << 20,
        allow_scripts=True,
        access_log=False,
    )


class FakeArc:
    """Мини-сервер ARC: отдаёт исходники, принимает пакет и отчёт о сборке."""

    def __init__(self) -> None:
        self.source = b""
        self.source_token = "source-token"
        self.callback_token = "callback-token"
        self.source_requests = 0
        self.artifact: tuple[str, bytes] | None = None
        self.complete: dict[str, object] | None = None
        self.complete_paths: list[str] = []
        self.artifact_requests = 0
        # Если список не пуст, статусы ответов берутся из него по очереди.
        self.source_statuses: list[int] = []
        self.artifact_statuses: list[int] = []
        self.complete_statuses: list[int] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeArcHandler)
        self._server.arc = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def payload(
        self, *, build_id: str = "b1", result_filename: str = "Demo-1.0.zip", **overrides: object
    ) -> dict[str, object]:
        """Подписанное задание в том виде, в котором его присылает ARC."""
        base = self.base_url
        source = {
            "url": f"{base}/api/ci/builds/{build_id}/source",
            "header": "X-ARC-Source-Token",
            "token": self.source_token,
            "filename": "src.zip",
            "sha256": hashlib.sha256(self.source).hexdigest(),
            "size": len(self.source),
        }
        callback = {
            "artifact_url": f"{base}/api/ci/builds/{build_id}/artifact",
            "complete_url": f"{base}/api/ci/builds/{build_id}/complete",
            "header": "X-ARC-Callback-Token",
            "token": self.callback_token,
        }
        payload: dict[str, object] = {
            "build_id": build_id,
            "app": {"id": "a1", "slug": "demo", "name": "Демо"},
            "version": "1.0",
            "source": source,
            "callback": callback,
            "result_filename": result_filename,
        }
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(payload.get(key), dict):
                payload[key] = {**payload[key], **value}  # type: ignore[arg-type]
            else:
                payload[key] = value
        return payload


def _next(statuses: list[int], default: int) -> int:
    return statuses.pop(0) if statuses else default


class _FakeArcHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:  # noqa: A002 — имя задано стандартом
        pass

    @property
    def arc(self) -> FakeArc:
        return self.server.arc  # type: ignore[attr-defined]

    def _reply(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 — имя задано стандартом
        arc = self.arc
        if not self.path.endswith("/source"):
            self._reply(404, b'{"detail": "not found"}')
            return
        arc.source_requests += 1
        if self.headers.get("X-ARC-Source-Token") != arc.source_token:
            self._reply(403, b'{"detail": "invalid source token"}')
            return
        status = _next(arc.source_statuses, 200)
        if status != 200:
            self._reply(status, b'{"detail": "source unavailable"}')
            return
        self._reply(200, arc.source, "application/zip")

    def do_POST(self) -> None:  # noqa: N802 — имя задано стандартом
        arc = self.arc
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.headers.get("X-ARC-Callback-Token") != arc.callback_token:
            self._reply(403, b'{"detail": "invalid callback token"}')
            return
        if self.path.endswith("/artifact"):
            arc.artifact_requests += 1
            status = _next(arc.artifact_statuses, 201)
            if status not in {200, 201}:
                self._reply(status, b'{"detail": "artifact rejected"}')
                return
            message = email.message_from_bytes(
                b"Content-Type: " + self.headers["Content-Type"].encode("latin-1") + b"\r\n\r\n" + body
            )
            part = message.get_payload()[0]
            data = part.get_payload(decode=True)
            arc.artifact = (part.get_filename(), data)
            reply = {"ok": True, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            self._reply(status, json.dumps(reply).encode("utf-8"))
        elif self.path.endswith("/complete"):
            arc.complete_paths.append(self.path)
            status = _next(arc.complete_statuses, 200)
            if status != 200:
                self._reply(status, b'{"detail": "complete rejected"}')
                return
            arc.complete = json.loads(body)
            self._reply(200, b'{"ok": true, "status": "pending_review"}')
        else:
            self._reply(404, b'{"detail": "not found"}')


@pytest.fixture()
def fake_arc() -> Iterator[FakeArc]:
    arc = FakeArc()
    try:
        yield arc
    finally:
        arc.close()
