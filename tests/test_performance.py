"""Оптимизации запросов: пакетная загрузка, ограниченное число запросов, очистка устаревших записей."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import event, func, select

from arc.assignments import target_label, target_labels, visible_for_user
from arc.catalog import latest_published_versions
from arc.constants import AppStatus, ArtifactState, VersionStatus
from arc.models import (
    App,
    Artifact,
    Assignment,
    AuthSession,
    Group,
    GroupMember,
    RateLimitBucket,
    RegistrationCode,
    Version,
    utcnow,
)
from arc.security import hash_token
from arc.worker import cleanup_expired


def _app(slug: str, *, status: str = AppStatus.PUBLISHED.value) -> App:
    return App(slug=slug, name=slug, status=status, distribution_rights="own")


def _version(app: App, number: str, *, published: bool = True, artifact: Artifact | None = None) -> Version:
    return Version(
        app_id=app.id,
        version=number,
        status=VersionStatus.PUBLISHED.value if published else VersionStatus.DRAFT.value,
        published_at=utcnow() if published else None,
        artifact_id=artifact.id if artifact else None,
    )


def _artifact(name: str) -> Artifact:
    return Artifact(
        sha256=hash_token(name),
        size=10,
        filename=name,
        kind="package",
        state=ArtifactState.PUBLIC.value,
        storage_key=f"public/{name}",
    )


def _count_queries(engine, action):
    counter = {"n": 0}

    def before(_conn, _cursor, _statement, _parameters, _context, _executemany):
        counter["n"] += 1

    event.listen(engine, "before_cursor_execute", before)
    try:
        result = action()
    finally:
        event.remove(engine, "before_cursor_execute", before)
    return result, counter["n"]


def test_latest_versions_are_ranked_in_the_database(db):
    first = _app("first")
    second = _app("second")
    hidden = _app("hidden", status=AppStatus.UNPUBLISHED.value)
    db.add_all([first, second, hidden])
    db.flush()
    old_file = _artifact("old.exe")
    new_file = _artifact("new.exe")
    db.add_all([old_file, new_file])
    db.flush()
    old = _version(first, "1.0.0", artifact=old_file)
    old.published_at = utcnow() - timedelta(days=2)
    new = _version(first, "2.0.0", artifact=new_file)
    draft = _version(first, "3.0.0", published=False)
    only = _version(second, "1.0.0")
    db.add_all([old, new, draft, only])
    db.commit()

    versions, queries = _count_queries(
        db.get_bind(), lambda: latest_published_versions(db, [first.id, second.id, hidden.id])
    )
    assert queries == 2, "ранжирование и файлы версий — два запроса"
    assert versions[first.id].id == new.id
    assert versions[second.id].id == only.id
    assert hidden.id not in versions
    # Файлы уже загружены: обращение к ним не создаёт запросов.
    assert "artifact" in versions[first.id].__dict__
    _item, extra = _count_queries(db.get_bind(), lambda: versions[first.id].artifact)
    assert extra == 0


def test_visible_assignments_use_a_bounded_number_of_queries(db, owner, plain_user):
    apps = [_app(f"app-{index}") for index in range(4)]
    unpublished = _app("app-hidden", status=AppStatus.UNPUBLISHED.value)
    db.add_all([*apps, unpublished])
    db.flush()
    versions = [_version(app, "1.0.0") for app in apps]
    older = _version(apps[1], "0.9.0")
    older.published_at = utcnow() - timedelta(days=1)
    db.add_all([*versions, older])
    db.flush()
    group = Group(name="Отдел")
    db.add(group)
    db.flush()
    db.add(GroupMember(group_id=group.id, user_id=plain_user.id))
    db.add_all(
        [
            Assignment(app_id=apps[0].id, user_id=plain_user.id, created_by=owner.id),
            Assignment(
                app_id=apps[1].id, user_id=plain_user.id, version_id=versions[1].id, created_by=owner.id
            ),
            Assignment(app_id=apps[2].id, group_id=group.id, created_by=owner.id),
            Assignment(app_id=apps[3].id, group_id=group.id, created_by=owner.id),
            Assignment(app_id=unpublished.id, user_id=plain_user.id, created_by=owner.id),
        ]
    )
    db.commit()

    items, queries = _count_queries(db.get_bind(), lambda: visible_for_user(db, plain_user.id))
    assert queries <= 6, f"число запросов не должно расти с числом назначений (получено {queries})"
    by_slug = {item.app.slug: item for item in items}
    assert set(by_slug) == {"app-0", "app-1", "app-2", "app-3"}
    assert by_slug["app-1"].version.id == versions[1].id
    assert by_slug["app-0"].version.id == versions[0].id
    assert by_slug["app-2"].version.id == versions[2].id
    # Закреплённая версия не опубликована — показывается последняя опубликованная.
    versions[1].status = VersionStatus.DRAFT.value
    db.commit()
    db.expire_all()
    items = visible_for_user(db, plain_user.id)
    by_slug = {item.app.slug: item for item in items}
    assert by_slug["app-1"].version.id == older.id


def test_target_labels_match_the_single_label(db, owner, plain_user):
    app = _app("labels")
    group = Group(name="Отдел")
    db.add_all([app, group])
    db.flush()
    assignments = [
        Assignment(app_id=app.id, user_id=plain_user.id, created_by=owner.id),
        Assignment(app_id=app.id, group_id=group.id, created_by=owner.id),
    ]
    db.add_all(assignments)
    db.commit()
    # Удалённые пользователь и группа: объекты не сохраняются, подпись всё равно нужна.
    assignments += [
        Assignment(id="d" * 32, app_id=app.id, user_id="d" * 32, created_by=owner.id),
        Assignment(id="f" * 32, app_id=app.id, group_id="f" * 32, created_by=owner.id),
    ]

    labels = target_labels(db, assignments)
    assert labels == {item.id: target_label(db, item) for item in assignments}
    assert labels[assignments[0].id] == plain_user.email
    assert labels[assignments[1].id] == "Группа: Отдел"
    assert labels[assignments[2].id] == "удалённый пользователь"
    assert labels[assignments[3].id] == "удалённая группа"


def test_cleanup_removes_only_stale_records(db, plain_user):
    now = utcnow()
    stale_session = AuthSession(
        id=hash_token("stale"),
        user_id=plain_user.id,
        csrf_token="x",
        expires_at=now - timedelta(days=3),
    )
    fresh_session = AuthSession(
        id=hash_token("fresh"),
        user_id=plain_user.id,
        csrf_token="x",
        expires_at=now + timedelta(hours=1),
    )
    db.add_all([stale_session, fresh_session])
    db.add_all(
        [
            RegistrationCode(
                code_hash=hash_token("old-code"),
                user_id=plain_user.id,
                expires_at=now - timedelta(days=2),
            ),
            RegistrationCode(
                code_hash=hash_token("new-code"),
                user_id=plain_user.id,
                expires_at=now + timedelta(minutes=10),
            ),
        ]
    )
    db.add_all(
        [
            RateLimitBucket(key="old", count=3, window_start=now - timedelta(days=2)),
            RateLimitBucket(
                key="blocked",
                count=9,
                window_start=now - timedelta(days=2),
                blocked_until=now + timedelta(minutes=5),
            ),
            RateLimitBucket(key="recent", count=1, window_start=now - timedelta(minutes=1)),
        ]
    )
    db.commit()

    removed = cleanup_expired(db, now)
    db.commit()
    assert removed == {"sessions": 1, "registration_codes": 1, "rate_limit_buckets": 1}
    assert {row[0] for row in db.execute(select(AuthSession.id))} == {fresh_session.id}
    assert int(db.execute(select(func.count()).select_from(RegistrationCode)).scalar_one()) == 1
    assert {row[0] for row in db.execute(select(RateLimitBucket.key))} == {"blocked", "recent"}
