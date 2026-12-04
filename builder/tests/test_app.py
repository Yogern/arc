"""Служба сборщика: пароль администратора, версия, точка входа."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from arcbuilder import __version__
from arcbuilder.app import Service, ensure_admin_password
from arcbuilder.config import Config
from conftest import ADMIN_PASSWORD, WEBHOOK_SECRET

BUILDER_ROOT = Path(__file__).resolve().parents[1]


def test_admin_password_from_config(config: Config) -> None:
    assert ensure_admin_password(config) == ADMIN_PASSWORD
    assert not config.password_path.exists()


def test_admin_password_is_generated_once(config: Config, caplog: pytest.LogCaptureFixture) -> None:
    config = replace(config, admin_password="")
    with caplog.at_level("WARNING", logger="builder"):
        password = ensure_admin_password(config)
    assert len(password) >= 20
    assert password in caplog.text
    assert config.password_path.read_text(encoding="ascii").strip() == password
    if os.name == "posix":
        assert config.password_path.stat().st_mode & 0o077 == 0
    # Повторный запуск берёт тот же пароль из файла и не печатает его снова.
    caplog.clear()
    with caplog.at_level("WARNING", logger="builder"):
        assert ensure_admin_password(config) == password
    assert password not in caplog.text


def test_service_uses_generated_password(config: Config) -> None:
    service = Service(replace(config, admin_password=""))
    assert service.config.admin_password
    assert service.config.password_path.is_file()


def test_version_matches_project() -> None:
    pyproject = BUILDER_ROOT.parent / "pyproject.toml"
    if not pyproject.is_file():
        pytest.skip("тест запущен вне репозитория ARC")
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert __version__ == data["project"]["version"]


# --- Точка входа ---


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def request(port: int, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


class _DenyAll(BaseHTTPRequestHandler):
    """Заглушка ARC, которая всё отклоняет: задание быстро завершается ошибкой."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:  # noqa: A002 — имя задано стандартом
        pass

    def _deny(self) -> None:
        body = b'{"detail": "denied"}'
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _deny  # noqa: N815 — имя задано стандартом
    do_POST = _deny  # noqa: N815 — имя задано стандартом


def start_builder(tmp_path: Path, port: int, arc_base: str) -> subprocess.Popen:
    env = {key: value for key, value in os.environ.items() if not key.startswith("ARC_BUILDER_")}
    env.update(
        {
            "PORT": str(port),
            "ARC_BUILDER_HOST": "127.0.0.1",
            "ARC_BUILDER_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "ARC_BUILDER_ARC_BASE_URL": arc_base,
            "ARC_BUILDER_PASSWORD": ADMIN_PASSWORD,
            "ARC_BUILDER_DATA_DIR": str(tmp_path / "data"),
            "ARC_BUILDER_ACCESS_LOG": "0",
        }
    )
    return subprocess.Popen(
        [sys.executable, "start.py"],
        cwd=BUILDER_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def wait_for_health(port: int, process: subprocess.Popen, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"сборщик завершился раньше времени: {process.communicate()[0]}")
        try:
            status, body = request(port, "GET", "/healthz")
            if status == 200:
                return json.loads(body)
        except OSError:
            pass
        time.sleep(0.1)
    raise AssertionError("сборщик не ответил на /healthz")


@pytest.mark.skipif(os.name != "posix", reason="нужен SIGTERM")
def test_entry_point_serves_and_stops(tmp_path: Path) -> None:
    deny = ThreadingHTTPServer(("127.0.0.1", 0), _DenyAll)
    threading.Thread(target=deny.serve_forever, daemon=True).start()
    arc_base = f"http://127.0.0.1:{deny.server_address[1]}"
    port = free_port()
    process = start_builder(tmp_path, port, arc_base)
    try:
        health = wait_for_health(port, process)
        assert health["status"] == "ok"
        assert health["worker"] is True
        assert health["version"] == __version__

        assert request(port, "GET", "/")[0] == 401
        token = base64.b64encode(f"admin:{ADMIN_PASSWORD}".encode()).decode()
        status, body = request(port, "GET", "/", headers={"Authorization": f"Basic {token}"})
        assert status == 200
        assert b"ARC Builder" in body

        payload = {
            "build_id": "b1",
            "app": {"id": "a1", "slug": "demo", "name": "Демо"},
            "version": "1.0",
            "source": {
                "url": f"{arc_base}/api/ci/builds/b1/source",
                "header": "X-ARC-Source-Token",
                "token": "source-token",
                "filename": "src.zip",
                "sha256": "a" * 64,
                "size": 10,
            },
            "callback": {
                "artifact_url": f"{arc_base}/api/ci/builds/b1/artifact",
                "complete_url": f"{arc_base}/api/ci/builds/b1/complete",
                "header": "X-ARC-Callback-Token",
                "token": "callback-token",
            },
            "result_filename": "Demo.zip",
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        signature = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        status, body = request(
            port,
            "POST",
            "/hooks/build",
            raw,
            {
                "Content-Type": "application/json",
                "X-ARC-Event": "build.requested",
                "X-ARC-Signature": signature,
            },
        )
        assert status == 202
        job_id = json.loads(body)["job_id"]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            _, body = request(port, "GET", f"/api/jobs/{job_id}", headers={"Authorization": f"Basic {token}"})
            if json.loads(body)["status"] == "failed":
                break
            time.sleep(0.05)
        assert json.loads(body)["message"].startswith("ARC не отдал исходники: HTTP 403")

        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=20)[0]
        assert process.returncode == 0
        assert "ARC Builder" in output
        assert "Сборщик остановлен" in output
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
        deny.shutdown()
        deny.server_close()


@pytest.mark.skipif(os.name != "posix", reason="нужен SIGTERM")
def test_entry_point_reports_configuration_errors(tmp_path: Path) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("ARC_BUILDER_")}
    env["ARC_BUILDER_ARC_BASE_URL"] = "https://fog.wisp.uno"
    result = subprocess.run(
        [sys.executable, "start.py"], cwd=BUILDER_ROOT, env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 1
    assert "ОШИБКА" in result.stderr
    assert "ARC_BUILDER_WEBHOOK_SECRET" in result.stderr
