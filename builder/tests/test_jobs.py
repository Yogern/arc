"""Задания: разбор webhook, история, очередь и полный цикл сборки."""

from __future__ import annotations

import hashlib
import io
import json
import time
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from arcbuilder import arcclient
from arcbuilder.app import Service
from arcbuilder.config import Config
from arcbuilder.jobs import (
    INTERRUPTED,
    QUEUED,
    RUNNING,
    SUCCEEDED,
    SUPERSEDED,
    Job,
    QueueFull,
    Registry,
    WebhookError,
    parse_webhook,
)

SOURCE_FILES = {
    "app/main.py": b"print('hello')\n",
    "app/readme.txt": b"readme\n" * 40,
    "bin/tool.exe": b"MZ" + b"\0" * 500,
}


def make_source(files: dict[str, bytes] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in (files or SOURCE_FILES).items():
            archive.writestr(name, data)
    return buffer.getvalue()


def wait_for(service: Service, job_id: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = service.job(job_id)
        if job is not None and job["status"] not in {"queued", "running"}:
            return job
        time.sleep(0.02)
    raise AssertionError(f"задание {job_id} не завершилось: {service.job(job_id)}")


def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arcclient.time, "sleep", lambda _seconds: None)


# --- Разбор задания ---


def test_parse_webhook_builds_clean_task(config: Config, fake_arc) -> None:
    payload = fake_arc.payload()
    task = parse_webhook(payload, replace(config, arc_base_url=fake_arc.base_url))
    job = task.job
    assert job.build_id == "b1"
    assert job.app_slug == "demo"
    assert job.app_name == "Демо"
    assert job.version == "1.0"
    assert job.result_filename == "Demo-1.0.zip"
    assert job.status == QUEUED
    assert job.source_sha256 == hashlib.sha256(fake_arc.source).hexdigest()
    assert job.fingerprint == hashlib.sha256(b"source-token").hexdigest()[:16]
    # В историю и ответы токены не попадают.
    public = job.to_public()
    assert "source-token" not in json.dumps(public, ensure_ascii=False)
    assert "callback-token" not in json.dumps(public, ensure_ascii=False)
    # В задании остаются только известные поля.
    assert set(task.payload) == {"build_id", "app", "version", "source", "callback", "result_filename"}
    assert task.payload["source"]["token"] == "source-token"


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"build_id": ""}, 400),
        ({"build_id": 5}, 400),
        ({"version": "v" * 61}, 400),
        ({"app": "demo"}, 400),
        ({"source": None}, 400),
        ({"callback": []}, 400),
        ({"source": {"url": "https://evil.example/source"}}, 400),
        ({"callback": {"complete_url": "https://evil.example/complete"}}, 400),
        ({"source": {"sha256": "abc"}}, 400),
        ({"source": {"sha256": "z" * 64}}, 400),
        ({"source": {"size": -1}}, 400),
        ({"source": {"size": True}}, 400),
        ({"source": {"size": "10"}}, 400),
        ({"source": {"token": ""}}, 400),
        ({"callback": {"token": ""}}, 400),
        ({"source": {"header": ""}}, 400),
    ],
)
def test_parse_webhook_rejects_bad_payloads(config: Config, fake_arc, change: dict, status: int) -> None:
    payload = fake_arc.payload(**change)
    with pytest.raises(WebhookError) as error:
        parse_webhook(payload, replace(config, arc_base_url=fake_arc.base_url))
    assert error.value.status == status
    assert error.value.message


def test_parse_webhook_rejects_non_objects(config: Config) -> None:
    for payload in ([], "text", 5, None):
        with pytest.raises(WebhookError) as error:
            parse_webhook(payload, config)
        assert error.value.status == 400


def test_webhook_urls_must_match_configured_arc(config: Config, fake_arc) -> None:
    with pytest.raises(WebhookError, match="основной сервер ARC"):
        parse_webhook(fake_arc.payload(), config)
    assert config.arc_base_url == "https://arc.example.org"


# --- История ---


def make_job(build_id: str = "b1", token: str = "token") -> Job:
    return Job(
        id=f"job-{build_id}-{token}",
        build_id=build_id,
        app_slug="demo",
        app_name="Демо",
        version="1.0",
        source_filename="src.zip",
        source_size=10,
        source_sha256="a" * 64,
        result_filename="Demo.zip",
        fingerprint=hashlib.sha256(token.encode()).hexdigest()[:16],
    )


def test_registry_submit_duplicate_and_supersede(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "jobs.json", 10)
    first = make_job()
    assert registry.submit(first) is None
    assert registry.submit(make_job()) is first  # тот же build_id и тот же токен
    assert registry.find_active("b1") is first

    second = make_job(token="new-token")
    assert registry.submit(second) is None
    assert first.status == SUPERSEDED
    assert first.finished_at > 0
    assert registry.find_active("b1") is second
    assert [job.id for job in registry.active()] == [second.id]
    assert registry.is_superseded(first) and not registry.is_superseded(second)
    assert registry.recent()[0] is second
    assert registry.counts()["superseded"] == 1


def test_registry_finish_and_limits(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "jobs.json", 3)
    for index in range(5):
        registry.submit(make_job(build_id=f"b{index}"))
    assert len(registry.recent()) == 3
    assert [job.build_id for job in registry.recent()] == ["b4", "b3", "b2"]

    job = registry.find_active("b3")
    assert job is not None
    registry.start(job)
    assert job.status == RUNNING and job.started_at > 0
    registry.finish(job)
    assert job.finished_at > 0
    assert registry.find_active("b3") is None
    assert [job.build_id for job in registry.active()] == ["b2", "b4"]


def test_registry_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    registry = Registry(path, 10)
    done = make_job(build_id="done")
    registry.submit(done)
    registry.start(done)
    done.status = SUCCEEDED
    done.result_size = 123
    done.result_sha256 = "b" * 64
    done.say("Сборка завершена")
    registry.finish(done)
    running = make_job(build_id="running")
    registry.submit(running)
    registry.start(running)

    restored = Registry(path, 10)
    restored.load()
    loaded_done = restored.get(done.id)
    assert loaded_done is not None
    assert loaded_done.status == SUCCEEDED
    assert loaded_done.result_size == 123
    assert loaded_done.result_sha256 == "b" * 64
    assert loaded_done.log == done.log
    assert loaded_done.fingerprint == done.fingerprint
    loaded_running = restored.get(running.id)
    assert loaded_running is not None
    assert loaded_running.status == INTERRUPTED
    assert loaded_running.finished_at > 0
    assert restored.active() == []


def test_registry_ignores_broken_history(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    for content in ("{ это не json", '{"jobs": []}', '[{"id": "x"}, 5, null]'):
        path.write_text(content, encoding="utf-8")
        registry = Registry(path, 10)
        registry.load()
        assert registry.recent() == []
    missing = Registry(tmp_path / "missing.json", 10)
    missing.load()
    assert missing.recent() == []


def test_log_tail_is_bounded() -> None:
    job = make_job()
    for index in range(500):
        job.say(f"строка {index} " + "x" * 300)
    assert len(job.log) == 400
    tail = job.log_tail
    assert tail.count("\n") < 40
    assert len(tail) <= 4000
    assert "строка 499" in tail


# --- Полный цикл ---


def test_successful_build_end_to_end(config: Config, fake_arc, monkeypatch) -> None:
    no_sleep(monkeypatch)
    fake_arc.source = make_source()
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, status = service.accept(fake_arc.payload())
        assert status == 202
        assert result["status"] == QUEUED
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()

    assert job["status"] == SUCCEEDED
    assert job["recipe"] == "zip"
    assert job["message"].startswith("Собрано: Demo-1.0.zip (")
    assert job["message"].endswith(" Б)")
    assert job["result"]["size"] == len(fake_arc.artifact[1])
    assert job["result"]["filename"] == "Demo-1.0.zip"
    assert job["result"]["sha256"] == hashlib.sha256(fake_arc.artifact[1]).hexdigest()
    assert job["run_url"] == f"https://build.example.org/jobs/{job['id']}"
    assert job["duration_seconds"] is not None
    assert fake_arc.artifact is not None
    assert fake_arc.artifact[0] == "Demo-1.0.zip"
    with zipfile.ZipFile(io.BytesIO(fake_arc.artifact[1])) as package:
        assert package.namelist() == ["app/main.py", "app/readme.txt", "bin/tool.exe"]
    assert fake_arc.complete is not None
    assert fake_arc.complete["status"] == "success"
    assert fake_arc.complete["run_url"] == job["run_url"]
    assert "Пакет принят ARC" in str(fake_arc.complete["log_tail"])
    assert "Сборка завершена" in job["log"][-1]
    # Рабочие файлы удалены, история сохранена.
    assert list(service.config.work_root.iterdir()) == []
    saved = json.loads(service.config.history_path.read_text(encoding="utf-8"))
    assert [entry["id"] for entry in saved] == [job["id"]]


def test_recipe_from_manifest(config: Config, fake_arc) -> None:
    fake_arc.source = make_source(
        {
            "arc-build.json": json.dumps(
                {"recipe": "zip", "top_level": "Demo-1.0", "exclude": ["**/*.exe"]}
            ).encode(),
            "app/main.py": b"print('hello')\n",
            "bin/tool.exe": b"MZ",
        }
    )
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload())
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == SUCCEEDED
    with zipfile.ZipFile(io.BytesIO(fake_arc.artifact[1])) as package:
        assert package.namelist() == ["Demo-1.0/app/main.py"]


def test_script_recipe_end_to_end(config: Config, fake_arc) -> None:
    fake_arc.source = make_source(
        {
            "arc-build.json": b'{"recipe": "script"}',
            "build.py": (
                b"import os\n"
                b"with open(os.environ['ARC_RESULT'], 'wb') as stream:\n"
                b"    stream.write(b'MZ' + b'\\0' * 32)\n"
            ),
        }
    )
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload(result_filename="Demo.exe"))
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == SUCCEEDED
    assert job["recipe"] == "script"
    assert fake_arc.artifact[1].startswith(b"MZ")


def test_checksum_mismatch_is_reported_to_arc(config: Config, fake_arc, monkeypatch) -> None:
    no_sleep(monkeypatch)
    fake_arc.source = make_source()
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload(source={"sha256": "0" * 64}))
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == "failed"
    assert "контрольная сумма" in job["message"]
    assert fake_arc.source_requests == 3  # три попытки скачивания
    assert fake_arc.artifact is None
    assert fake_arc.complete["status"] == "failed"
    assert "контрольная сумма" in str(fake_arc.complete["message"])


def test_source_over_limit_is_rejected_without_download(config: Config, fake_arc) -> None:
    fake_arc.source = make_source()
    service = Service(replace(config, arc_base_url=fake_arc.base_url, max_source_bytes=10))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload())
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == "failed"
    assert "больше лимита" in job["message"]
    assert fake_arc.source_requests == 0
    assert fake_arc.complete["status"] == "failed"


def test_bad_result_extension_fails_before_download(config: Config, fake_arc) -> None:
    fake_arc.source = make_source()
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload(result_filename="Demo.tar.gz"))
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == "failed"
    assert "расширение" in job["message"]
    assert fake_arc.source_requests == 0


def test_package_that_arc_would_reject_fails(config: Config, fake_arc) -> None:
    fake_arc.source = make_source(
        {"arc-build.json": b'{"recipe": "file", "entry": "readme.txt"}', "readme.txt": b"just text"}
    )
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload(result_filename="Demo.exe"))
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == "failed"
    assert "не соответствует" in job["message"]
    assert fake_arc.artifact is None
    assert fake_arc.complete["status"] == "failed"


def test_arc_rejecting_artifact_fails_the_job(config: Config, fake_arc, monkeypatch) -> None:
    no_sleep(monkeypatch)
    fake_arc.source = make_source()
    fake_arc.artifact_statuses = [500, 502, 500]
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload())
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == "failed"
    assert "ARC отклонил пакет" in job["message"]
    assert fake_arc.artifact_requests == 3
    assert fake_arc.complete["status"] == "failed"


def test_arc_rejecting_the_report_fails_the_job(config: Config, fake_arc, monkeypatch) -> None:
    no_sleep(monkeypatch)
    fake_arc.source = make_source()
    fake_arc.complete_statuses = [403, 403]
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload())
        job = wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == "failed"
    assert "ARC отклонил отчёт" in job["message"]
    assert fake_arc.artifact is not None


def test_duplicate_webhook_runs_once(config: Config, fake_arc) -> None:
    fake_arc.source = make_source()
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    first, status = service.accept(fake_arc.payload())
    assert status == 202
    again, status = service.accept(fake_arc.payload())
    assert status == 200
    assert again["job_id"] == first["job_id"]
    assert len(service.jobs()) == 1

    service.worker.start()
    try:
        job = wait_for(service, first["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == SUCCEEDED
    assert len(fake_arc.complete_paths) == 1


def test_new_token_supersedes_the_previous_job(config: Config, fake_arc) -> None:
    fake_arc.source = make_source()
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    first, _ = service.accept(fake_arc.payload())
    fake_arc.source_token = "another-token"
    second, status = service.accept(fake_arc.payload(source={"token": "another-token"}))
    assert status == 202
    assert second["job_id"] != first["job_id"]
    assert service.job(first["job_id"])["status"] == SUPERSEDED

    service.worker.start()
    try:
        job = wait_for(service, second["job_id"])
    finally:
        service.worker.stop()
    assert job["status"] == SUCCEEDED
    assert service.job(first["job_id"])["status"] == SUPERSEDED
    assert len(fake_arc.complete_paths) == 1


def test_queue_full(config: Config, fake_arc) -> None:
    fake_arc.source = make_source()
    service = Service(replace(config, arc_base_url=fake_arc.base_url, queue_size=1))
    service.prepare()
    service.accept(fake_arc.payload(build_id="b1"))
    with pytest.raises(QueueFull):
        service.accept(fake_arc.payload(build_id="b2"))
    assert [job["build_id"] for job in service.jobs()] == ["b1"]
    assert service.health()["queued"] == 1


def test_prepare_clears_leftovers_and_keeps_history(config: Config, fake_arc) -> None:
    fake_arc.source = make_source()
    service = Service(replace(config, arc_base_url=fake_arc.base_url))
    service.prepare()
    service.worker.start()
    try:
        result, _ = service.accept(fake_arc.payload())
        wait_for(service, result["job_id"])
    finally:
        service.worker.stop()
    leftover = service.config.work_root / "stale"
    leftover.mkdir()
    (leftover / "file.bin").write_bytes(b"x")
    (service.config.work_root / "stray.txt").write_text("x")

    restarted = Service(replace(config, arc_base_url=fake_arc.base_url))
    restarted.prepare()
    assert list(restarted.config.work_root.iterdir()) == []
    assert [job["id"] for job in restarted.jobs()] == [result["job_id"]]
    assert restarted.jobs()[0]["status"] == SUCCEEDED
    info = restarted.info()
    assert info["counts"]["succeeded"] == 1
    assert info["limits"]["max_files"] == 1000
    assert info["arc_base_url"] == fake_arc.base_url
