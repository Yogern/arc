"""Консоль сервера: help, однозначные ответы, мастер создания администратора, release."""

from __future__ import annotations

import io

import pytest
from sqlalchemy import select

from arc.console import Console
from arc.constants import AppStatus, Role, VersionStatus
from arc.models import App, User, Version
from arc.security import verify_password

PASSWORD = "Очень-Длинный-Пароль-2026!"


def run(console: Console, *lines: str) -> str:
    for line in lines:
        console.execute(line)
    return console.out.getvalue()


@pytest.fixture()
def console(app, settings):
    return Console(out=io.StringIO(), stdin=io.StringIO(""), settings=settings)


def test_help_lists_commands_and_reports_success(console):
    output = run(console, "help")
    for command in ("status", "create-admin", "admin-guide", "release", "files", "exit"):
        assert command in output
    assert output.rstrip().endswith("[УСПЕХ] Список команд показан.")


def test_help_for_one_command_shows_usage(console):
    output = run(console, "help release")
    assert "release <slug> <версия> <путь к файлу>" in output
    assert "[УСПЕХ]" in output
    missing = run(console, "help nonexistent")
    assert "[ОШИБКА]" in missing
    assert "Введите help без аргументов" in missing


def test_unknown_command_is_reported_with_hints(console):
    output = run(console, "statuss")
    assert "[ОШИБКА] Неизвестная команда «statuss»" in output
    assert "status" in output  # похожая команда
    assert "help" in output


def test_empty_and_comment_lines_do_nothing(console):
    assert run(console, "", "   ", "# комментарий") == ""


def test_wrong_arguments_explain_the_right_form(console):
    output = run(console, "release demo")
    assert "[ОШИБКА]" in output
    assert "release <slug> <версия> <путь к файлу>" in output
    output = run(console, "delete-file")
    assert "[ОШИБКА]" in output
    assert "delete-file <id>" in output


def test_status_and_check_work(console):
    output = run(console, "status", "check")
    assert output.count("[УСПЕХ]") == 2
    assert "[ОШИБКА]" not in output
    assert "ARC" in output


def test_admin_guide_is_detailed(console):
    output = run(console, "admin-guide")
    assert "ПОДРОБНАЯ ИНСТРУКЦИЯ" in output
    assert "create-admin" in output
    assert "/login" in output
    assert "Частые ошибки" in output
    assert "[УСПЕХ]" in output


def test_create_admin_wizard_creates_owner(app, settings, db):
    answers = io.StringIO("admin@example.org\nАдминистратор\nowner\nда\n")
    passwords = iter([PASSWORD, PASSWORD])
    console = Console(
        out=io.StringIO(),
        stdin=answers,
        settings=settings,
        password_reader=lambda _prompt: next(passwords),
    )
    output = run(console, "create-admin")
    assert "[УСПЕХ] Администратор admin@example.org создан." in output
    assert "[ОШИБКА]" not in output
    user = db.execute(select(User).where(User.email == "admin@example.org")).scalar_one()
    assert user.role == Role.OWNER.value
    assert user.display_name == "Администратор"
    assert verify_password(user.password_hash, PASSWORD)


def test_create_admin_reports_weak_password_and_asks_again(app, settings, db):
    answers = io.StringIO("admin@example.org\n\nowner\nда\n")
    passwords = iter(["короткий", "короткий", PASSWORD, PASSWORD])
    console = Console(
        out=io.StringIO(),
        stdin=answers,
        settings=settings,
        password_reader=lambda _prompt: next(passwords),
    )
    output = run(console, "create-admin")
    assert "[ОШИБКА] Пароль не подходит" in output
    assert "[УСПЕХ]" in output
    assert db.execute(select(User).where(User.email == "admin@example.org")).scalar_one()


def test_create_admin_reports_mismatched_passwords(app, settings, db):
    answers = io.StringIO("admin@example.org\n\nowner\nда\n")
    passwords = iter([PASSWORD, PASSWORD + "x", PASSWORD, PASSWORD])
    console = Console(
        out=io.StringIO(),
        stdin=answers,
        settings=settings,
        password_reader=lambda _prompt: next(passwords),
    )
    output = run(console, "create-admin")
    assert "Пароли не совпадают" in output
    assert "[УСПЕХ]" in output


def test_create_admin_can_be_cancelled(app, settings, db):
    answers = io.StringIO("admin@example.org\n\nowner\nнет\n")
    passwords = iter([PASSWORD, PASSWORD])
    console = Console(
        out=io.StringIO(),
        stdin=answers,
        settings=settings,
        password_reader=lambda _prompt: next(passwords),
    )
    output = run(console, "create-admin")
    assert "[ОШИБКА] Создание отменено пользователем." in output
    assert db.execute(select(User)).scalars().all() == []


def test_create_admin_non_interactive_and_duplicate(app, settings, db):
    console = Console(out=io.StringIO(), stdin=io.StringIO(""), settings=settings)
    output = run(
        console,
        f"create-admin --email editor@example.org --password '{PASSWORD}' --role editor",
    )
    assert "[УСПЕХ]" in output
    again = run(
        console,
        f"create-admin --email editor@example.org --password '{PASSWORD}' --role owner",
    )
    assert "[ОШИБКА]" in again
    assert "уже существует" in again
    bad = run(console, "create-admin --email not-an-email --password x")
    assert "[ОШИБКА]" in bad
    users = list(db.execute(select(User)).scalars())
    assert [user.role for user in users] == [Role.EDITOR.value]


def test_release_publishes_update_in_one_command(app, settings, db, tmp_path):
    payload = tmp_path / "arc-client.exe"
    payload.write_bytes(b"MZ" + b"\0" * 100)
    console = Console(out=io.StringIO(), stdin=io.StringIO(""), settings=settings)
    output = run(console, f"release arc-client 0.4.1 {payload} «Первое обновление»")
    assert "[УСПЕХ] Обновление arc-client 0.4.1 выпущено." in output
    app_row = db.execute(select(App).where(App.slug == "arc-client")).scalar_one()
    assert app_row.status == AppStatus.PUBLISHED.value
    assert app_row.is_system is True
    version = db.execute(select(Version).where(Version.app_id == app_row.id)).scalar_one()
    assert version.status == VersionStatus.PUBLISHED.value
    assert version.changelog == "«Первое обновление»"
    assert "arc-client" in run(console, "apps")
    assert "0.4.1" in run(console, "status")


def test_release_reports_unknown_app_and_missing_file(app, settings, tmp_path):
    console = Console(out=io.StringIO(), stdin=io.StringIO(""), settings=settings)
    output = run(console, f"release nope 1.0 {tmp_path / 'x.bin'}")
    assert "[ОШИБКА]" in output
    assert "не найдено" in output
    output = run(console, "release arc-client 1.0 /no/such/file")
    assert "[ОШИБКА]" in output
    assert "Файл не найден" in output


def test_files_and_delete_file(app, settings, client):
    token = client.post(
        "/api/v1/devices/register", json={"device_uid": "c" * 32, "client_version": "0.4.0"}
    ).json()["token"]
    upload = client.post(
        "/api/v1/files",
        files={"file": ("note.txt", b"hello", "text/plain")},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert upload.status_code == 201
    console = Console(out=io.StringIO(), stdin=io.StringIO(""), settings=settings)
    listing = run(console, "files")
    assert "note.txt" in listing
    assert "[УСПЕХ]" in listing
    file_id = upload.json()["id"]
    assert "[УСПЕХ]" in run(console, f"delete-file {file_id}")
    assert "[ОШИБКА]" in run(console, f"delete-file {file_id}")


def test_admins_and_users_report_missing_data(console):
    output = run(console, "admins")
    assert "[ОШИБКА]" in output
    assert "create-admin" in output
    assert "[ОШИБКА]" in run(console, "users")
    assert "[ОШИБКА]" in run(console, "apps")
    assert "[ОШИБКА]" in run(console, "devices")


def test_exit_closes_console(console):
    assert console.execute("exit") is False
    assert "[УСПЕХ]" in console.out.getvalue()
    assert console.execute("help") is True


def test_run_reads_commands_until_eof(app, settings):
    console = Console(out=io.StringIO(), stdin=io.StringIO("help\nexit\n"), settings=settings)
    console.run()
    output = console.out.getvalue()
    assert "Команды консоли ARC" in output
    assert output.count("arc> ") == 2
