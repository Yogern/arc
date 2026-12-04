"""HTTP-сервер сборщика: webhook, авторизация, страницы и ответы."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import socket
import threading
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import pytest
from arcbuilder import __version__
from arcbuilder.app import Service
from arcbuilder.config import Config
from arcbuilder.server import BuilderHTTPServer, Handler, LoginLimiter, verify_signature
from conftest import ADMIN_PASSWORD, WEBHOOK_SECRET


@pytest.fixture()
def server(config: Config) -> Iterator[tuple[str, Service]]:
    service = Service(config)
    service.prepare()
    httpd = BuilderHTTPServer("127.0.0.1", 0, service)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", service
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def call(
    base: str,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    parts = urlsplit(base)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, data
    finally:
        connection.close()


def basic(user: str = "admin", password: str = ADMIN_PASSWORD) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def signed(body: bytes, secret: str = WEBHOOK_SECRET, event: str = "build.requested") -> dict[str, str]:
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-ARC-Event": event, "X-ARC-Signature": signature}


def make_payload(build_id: str = "b1", token: str = "source-token") -> dict[str, Any]:
    base = "https://arc.example.org"
    return {
        "build_id": build_id,
        "app": {"id": "a1", "slug": "demo", "name": "Демо"},
        "version": "1.0",
        "source": {
            "url": f"{base}/api/ci/builds/{build_id}/source",
            "header": "X-ARC-Source-Token",
            "token": token,
            "filename": "src.zip",
            "sha256": "a" * 64,
            "size": 10,
        },
        "callback": {
            "artifact_url": f"{base}/api/ci/builds/{build_id}/artifact",
            "complete_url": f"{base}/api/ci/builds/{build_id}/complete",
            "header": "X-ARC-Callback-Token",
            "token": "callback-token",
        },
        "result_filename": "Demo.zip",
    }


def encode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def post_webhook(
    base: str, payload: dict[str, Any], headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    """Отправляет задание; без явных заголовков подпись считается по отправляемому телу."""
    body = encode(payload)
    return call(base, "POST", "/hooks/build", body=body, headers=headers or signed(body))


# --- Подпись ---


def test_verify_signature() -> None:
    body = b'{"build_id": "b1"}'
    signature = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert verify_signature(body, signature, "secret")
    assert verify_signature(body, f"  {signature}  ", "secret")
    assert not verify_signature(body + b" ", signature, "secret")
    assert not verify_signature(body, signature, "other")
    assert not verify_signature(body, signature[7:], "secret")
    assert not verify_signature(body, "", "secret")
    assert not verify_signature(body, "sha256=00", "secret")


# --- Открытые маршруты ---


def test_healthz_is_open(server) -> None:
    base, _ = server
    status, headers, body = call(base, "GET", "/healthz")
    assert status == 200
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert json.loads(body) == {
        "status": "ok",
        "version": __version__,
        "worker": False,
        "queued": 0,
        "running": 0,
    }
    status, headers, body = call(base, "HEAD", "/healthz")
    assert status == 200
    assert body == b""
    assert int(headers["content-length"]) > 0


def test_security_headers(server) -> None:
    base, _ = server
    _, headers, _ = call(base, "GET", "/healthz")
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    assert "default-src 'none'" in headers["content-security-policy"]
    assert headers["server"].strip() == f"ARC Builder/{__version__}"


# --- Авторизация ---


def test_pages_require_basic_auth(server) -> None:
    base, _ = server
    for path in ("/", "/jobs", "/jobs/abc", "/api/jobs", "/api/jobs/abc"):
        status, headers, body = call(base, "GET", path)
        assert status == 401, path
        assert headers["www-authenticate"] == 'Basic realm="ARC Builder", charset="UTF-8"'
        assert "admin" in body.decode("utf-8")

    for headers in (basic("user", ADMIN_PASSWORD), basic("admin", "wrong"), {"Authorization": "Basic !!!"}):
        status, _, _ = call(base, "GET", "/", headers=headers)
        assert status == 401


def test_pages_with_auth(server) -> None:
    base, service = server
    assert post_webhook(base, make_payload())[0] == 202
    job_id = service.jobs()[0]["id"]

    status, headers, body = call(base, "GET", "/", headers=basic())
    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    page = body.decode("utf-8")
    assert "ARC Builder" in page and __version__ in page
    assert "Демо" in page and "Demo.zip" in page and "https://arc.example.org" in page
    assert call(base, "GET", "/jobs", headers=basic())[0] == 200
    assert call(base, "GET", "/jobs/", headers=basic())[0] == 200

    status, _, body = call(base, "GET", f"/jobs/{job_id}", headers=basic())
    assert status == 200
    assert job_id in body.decode("utf-8")
    assert call(base, "GET", "/jobs/missing", headers=basic())[0] == 404

    status, _, body = call(base, "GET", "/api/jobs", headers=basic())
    assert status == 200
    jobs = json.loads(body)["jobs"]
    assert [job["id"] for job in jobs] == [job_id]
    assert "source-token" not in body.decode("utf-8")
    assert json.loads(call(base, "GET", f"/api/jobs/{job_id}", headers=basic())[2])["id"] == job_id
    status, _, body = call(base, "GET", "/api/jobs/missing", headers=basic())
    assert status == 404
    assert json.loads(body)["detail"]


def test_login_limiter(server, monkeypatch: pytest.MonkeyPatch) -> None:
    base, _ = server
    limiter = LoginLimiter()
    monkeypatch.setattr(Handler, "limiter", limiter)
    for _ in range(10):
        assert call(base, "GET", "/", headers=basic("admin", "wrong"))[0] == 401
    status, _, body = call(base, "GET", "/", headers=basic("admin", "wrong"))
    assert status == 429
    assert "Подождите минуту" in json.loads(body)["detail"]
    # Верный пароль снимает блокировку.
    assert call(base, "GET", "/", headers=basic())[0] == 200
    assert call(base, "GET", "/", headers=basic("admin", "wrong"))[0] == 401


def test_limiter_is_per_address() -> None:
    limiter = LoginLimiter()
    assert all(limiter.allow("10.0.0.1") for _ in range(10))
    assert not limiter.allow("10.0.0.1")
    assert limiter.allow("10.0.0.2")
    limiter.reset("10.0.0.1")
    assert limiter.allow("10.0.0.1")


# --- Прочие маршруты ---


def test_unknown_routes_and_methods(server) -> None:
    base, _ = server
    status, headers, body = call(base, "GET", "/nope")
    assert status == 404
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert "Такой страницы нет" in body.decode("utf-8")

    status, _, body = call(base, "POST", "/nope", body=b"{}", headers={"Content-Type": "application/json"})
    assert status == 404
    assert json.loads(body)["detail"] == "Такой страницы нет"

    for method in ("PUT", "PATCH", "DELETE", "OPTIONS"):
        status, _, body = call(base, method, "/", body=b"" if method != "OPTIONS" else None)
        assert status == 405, method
        assert json.loads(body)["detail"] == "Метод не поддерживается"


def test_malformed_request_gets_json(server) -> None:
    base, _ = server
    parts = urlsplit(base)
    with socket.create_connection((parts.hostname, parts.port), timeout=10) as sock:
        sock.sendall(b"NOT-A-REQUEST\r\n\r\n")
        sock.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    assert data.startswith(b"HTTP/1.1 400")
    assert json.loads(data.split(b"\r\n\r\n", 1)[1])["detail"]


# --- Webhook ---


def test_webhook_accepts_and_deduplicates(server) -> None:
    base, service = server
    payload = make_payload()
    body = encode(payload)
    status, headers, data = call(base, "POST", "/hooks/build", body=body, headers=signed(body))
    assert status == 202
    assert headers["content-type"] == "application/json; charset=utf-8"
    reply = json.loads(data)
    assert reply["ok"] is True
    assert reply["build_id"] == "b1"
    assert reply["status"] == "queued"
    assert service.job(reply["job_id"])["source"]["sha256"] == "a" * 64

    status, _, data = call(base, "POST", "/hooks/build", body=body, headers=signed(body))
    assert status == 200
    assert json.loads(data)["job_id"] == reply["job_id"]
    assert len(service.jobs()) == 1

    other = encode(make_payload(token="new"))
    assert call(base, "POST", "/hooks/build", body=other, headers=signed(other))[0] == 202
    assert service.job(reply["job_id"])["status"] == "superseded"


def test_webhook_rejects_bad_requests(server) -> None:
    base, service = server
    body = json.dumps(make_payload()).encode("utf-8")

    status, _, data = call(base, "POST", "/hooks/build", body=body, headers=signed(body, event="other.event"))
    assert status == 400 and "событие" in json.loads(data)["detail"]

    status, _, data = call(
        base, "POST", "/hooks/build", body=body, headers=signed(body, secret="wrong-secret")
    )
    assert status == 401 and "Подпись" in json.loads(data)["detail"]

    status, _, data = call(
        base, "POST", "/hooks/build", body=body, headers={"X-ARC-Event": "build.requested"}
    )
    assert status == 401

    status, _, data = call(base, "POST", "/hooks/build", body=b"{not json", headers=signed(b"{not json"))
    assert status == 400 and "JSON" in json.loads(data)["detail"]

    bad_payload = make_payload()
    bad_payload["source"]["url"] = "https://evil.example/source"
    status, _, data = post_webhook(base, bad_payload)
    assert status == 400 and "основной сервер ARC" in json.loads(data)["detail"]

    big = b"x" * (64 * 1024 + 1)
    status, _, data = call(base, "POST", "/hooks/build", body=big, headers=signed(big))
    assert status == 413
    assert service.jobs() == []


def test_webhook_requires_content_length(server) -> None:
    base, _ = server
    parts = urlsplit(base)
    with socket.create_connection((parts.hostname, parts.port), timeout=10) as sock:
        sock.sendall(b"POST /hooks/build HTTP/1.1\r\nHost: builder\r\n\r\n")
        data = sock.recv(65536)
    assert data.startswith(b"HTTP/1.1 411")
    assert b"Content-Length" in data


def test_webhook_reports_full_queue(config: Config) -> None:
    service = Service(replace(config, queue_size=1))
    service.prepare()
    httpd = BuilderHTTPServer("127.0.0.1", 0, service)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        first = json.dumps(make_payload("b1")).encode()
        second = json.dumps(make_payload("b2")).encode()
        assert call(base, "POST", "/hooks/build", body=first, headers=signed(first))[0] == 202
        status, _, data = call(base, "POST", "/hooks/build", body=second, headers=signed(second))
        assert status == 503
        assert "Очередь" in json.loads(data)["detail"]
        assert len(service.jobs()) == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
