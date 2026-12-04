"""Конфигурация: переменные окружения, файл ``.env``, проверки."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from arcbuilder.config import (
    DEFAULT_PORT,
    MIN_SECRET_LENGTH,
    ConfigError,
    load_config,
    read_env_file,
)

SECRET = "s" * 40
REQUIRED = {
    "ARC_BUILDER_WEBHOOK_SECRET": SECRET,
    "ARC_BUILDER_ARC_BASE_URL": "https://fog.wisp.uno",
}


def make_env(**extra: str) -> dict[str, str]:
    return {**REQUIRED, **extra}


def test_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path, make_env())
    assert config.host == "0.0.0.0"
    assert config.port == DEFAULT_PORT
    assert config.arc_base_url == "https://fog.wisp.uno"
    assert config.public_url == ""
    assert config.data_dir == tmp_path / "data"
    assert config.work_root == tmp_path / "data" / "work"
    assert config.history_path == tmp_path / "data" / "jobs.json"
    assert config.max_source_bytes == 96 << 20
    assert config.max_unpacked_bytes == 192 << 20
    assert config.max_result_bytes == 192 << 20
    assert config.max_files == 10_000
    assert config.queue_size == 8
    assert config.history_size == 100
    assert config.allow_scripts is True
    assert config.access_log is True


def test_port_precedence(tmp_path: Path) -> None:
    assert (
        load_config(tmp_path, make_env(PORT="1111", SERVER_PORT="2222", ARC_BUILDER_PORT="3333")).port == 1111
    )
    assert load_config(tmp_path, make_env(SERVER_PORT="2222", ARC_BUILDER_PORT="3333")).port == 2222
    assert load_config(tmp_path, make_env(ARC_BUILDER_PORT="3333")).port == 3333
    with pytest.raises(ConfigError):
        load_config(tmp_path, make_env(PORT="0"))
    with pytest.raises(ConfigError):
        load_config(tmp_path, make_env(PORT="abc"))


def test_values_and_limits(tmp_path: Path) -> None:
    config = load_config(
        tmp_path,
        make_env(
            ARC_BUILDER_ARC_BASE_URL="https://fog.wisp.uno/",
            ARC_BUILDER_PUBLIC_URL="https://build.example.org",
            ARC_BUILDER_PASSWORD="secret",
            ARC_BUILDER_DATA_DIR="var/builder",
            ARC_BUILDER_MAX_SOURCE_MB="10",
            ARC_BUILDER_MAX_UNPACKED_MB="20",
            ARC_BUILDER_MAX_RESULT_MB="30",
            ARC_BUILDER_MAX_FILES="50",
            ARC_BUILDER_QUEUE_SIZE="2",
            ARC_BUILDER_HISTORY_SIZE="10",
            ARC_BUILDER_SCRIPT_TIMEOUT="12.5",
            ARC_BUILDER_SCRIPT_MEMORY_MB="128",
            ARC_BUILDER_ALLOW_SCRIPTS="off",
            ARC_BUILDER_ACCESS_LOG="0",
            ARC_BUILDER_HOST="127.0.0.1",
        ),
    )
    assert config.arc_base_url == "https://fog.wisp.uno"
    assert config.public_url == "https://build.example.org"
    assert config.admin_password == "secret"
    assert config.data_dir == tmp_path / "var" / "builder"
    assert config.max_source_bytes == 10 << 20
    assert config.max_unpacked_bytes == 20 << 20
    assert config.max_result_bytes == 30 << 20
    assert config.max_files == 50
    assert config.queue_size == 2
    assert config.history_size == 10
    assert config.script_timeout == 12.5
    assert config.script_memory_bytes == 128 << 20
    assert config.allow_scripts is False
    assert config.access_log is False
    assert config.host == "127.0.0.1"
    assert config.job_url("abc") == "https://build.example.org/jobs/abc"


def test_missing_and_invalid_values(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="WEBHOOK_SECRET"):
        load_config(tmp_path, {"ARC_BUILDER_ARC_BASE_URL": "https://fog.wisp.uno"})
    with pytest.raises(ConfigError, match=str(MIN_SECRET_LENGTH)):
        load_config(tmp_path, make_env(ARC_BUILDER_WEBHOOK_SECRET="short"))
    with pytest.raises(ConfigError, match="ARC_BASE_URL"):
        load_config(tmp_path, {"ARC_BUILDER_WEBHOOK_SECRET": SECRET})
    for bad in (
        "fog.wisp.uno",
        "ftp://fog.wisp.uno",
        "https://fog.wisp.uno/path",
        "https://user@fog.wisp.uno",
    ):
        with pytest.raises(ConfigError):
            load_config(tmp_path, make_env(ARC_BUILDER_ARC_BASE_URL=bad))
    with pytest.raises(ConfigError, match="http"):
        load_config(tmp_path, make_env(ARC_BUILDER_ARC_BASE_URL="http://fog.wisp.uno"))
    assert load_config(tmp_path, make_env(ARC_BUILDER_ARC_BASE_URL="http://127.0.0.1:8000")).arc_base_url
    with pytest.raises(ConfigError):
        load_config(tmp_path, make_env(ARC_BUILDER_MAX_SOURCE_MB="0"))
    with pytest.raises(ConfigError):
        load_config(tmp_path, make_env(ARC_BUILDER_MAX_SOURCE_MB="many"))
    with pytest.raises(ConfigError):
        load_config(tmp_path, make_env(ARC_BUILDER_ALLOW_SCRIPTS="maybe"))
    with pytest.raises(ConfigError):
        load_config(tmp_path, make_env(ARC_BUILDER_HISTORY_SIZE="5"))


def test_env_file_and_panel_override(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "# комментарий",
                "export ARC_BUILDER_WEBHOOK_SECRET=" + SECRET,
                "ARC_BUILDER_ARC_BASE_URL='https://from-file.example'",
                'ARC_BUILDER_PASSWORD="from file"',
                "ARC_BUILDER_MAX_SOURCE_MB=7",
                "ARC_BUILDER_ACCESS_LOG=0",
            ]
        ),
        encoding="utf-8",
    )
    from_file = load_config(tmp_path, {})
    assert from_file.arc_base_url == "https://from-file.example"
    assert from_file.admin_password == "from file"
    assert from_file.max_source_bytes == 7 << 20
    assert from_file.access_log is False

    panel = load_config(tmp_path, {"ARC_BUILDER_ARC_BASE_URL": "https://from-panel.example"})
    assert panel.arc_base_url == "https://from-panel.example"

    (tmp_path / "other.env").write_text("ARC_BUILDER_ARC_BASE_URL=https://other.example\n", encoding="utf-8")
    other = load_config(tmp_path, {"ARC_BUILDER_ENV_FILE": "other.env", "ARC_BUILDER_WEBHOOK_SECRET": SECRET})
    assert other.arc_base_url == "https://other.example"


def test_read_env_file(tmp_path: Path) -> None:
    assert read_env_file(tmp_path / "missing.env") == {}
    path = tmp_path / "settings.env"
    path.write_text("\ufeff# bom\nA=1\nB = two words \nC='q'\nD=\"d\"\nexport E=5\n", encoding="utf-8")
    assert read_env_file(path) == {"A": "1", "B": "two words", "C": "q", "D": "d", "E": "5"}
    path.write_text("строка без знака равенства\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="строка 1"):
        read_env_file(path)


def test_uses_process_environment_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("ARC_BUILDER_") or name in {"PORT", "SERVER_PORT"}:
            monkeypatch.delenv(name)
    monkeypatch.setenv("ARC_BUILDER_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("ARC_BUILDER_ARC_BASE_URL", "https://fog.wisp.uno")
    monkeypatch.setenv("PORT", "8123")
    assert load_config(tmp_path).port == 8123
