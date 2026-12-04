"""Начальная схема ARC: пользователи, каталог, версии, артефакты, сборки, устройства, назначения, аудит, копии, задачи.

Revision ID: 0001_initial
Revises: 
Create Date: 2026-12-04 08:59:01.308290
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import arc.audit_ddl as audit_ddl
import arc.models  # noqa: F401 — пользовательский тип UTCDateTime


revision: str = '0001_initial'
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('users',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=False),
    sa.Column('password_hash', sa.String(length=255), nullable=False),
    sa.Column('role', sa.String(length=16), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('display_name', sa.String(length=120), nullable=False),
    sa.Column('mfa_enabled', sa.Boolean(), nullable=False),
    sa.Column('mfa_secret_enc', sa.Text(), nullable=True),
    sa.Column('mfa_pending_secret_enc', sa.Text(), nullable=True),
    sa.Column('mfa_recovery_hashes', sa.JSON(), nullable=False),
    sa.Column('preferences', sa.JSON(), nullable=False),
    sa.Column('failed_login_count', sa.Integer(), nullable=False),
    sa.Column('locked_until', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('last_login_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('deletion_requested_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('updated_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.CheckConstraint("role in ('owner', 'editor', 'viewer', 'user')", name='ck_users_role'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_users_email'), ['email'], unique=True)
        batch_op.create_index('ix_users_role_active', ['role', 'is_active'], unique=False)

    op.create_table('apps',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('slug', sa.String(length=64), nullable=False),
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('summary', sa.String(length=300), nullable=False),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('category', sa.String(length=80), nullable=False),
    sa.Column('publisher', sa.String(length=160), nullable=False),
    sa.Column('publisher_verified', sa.Boolean(), nullable=False),
    sa.Column('website_url', sa.String(length=500), nullable=False),
    sa.Column('license', sa.String(length=200), nullable=False),
    sa.Column('supported_windows', sa.JSON(), nullable=False),
    sa.Column('architectures', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('is_system', sa.Boolean(), nullable=False),
    sa.Column('distribution_rights', sa.String(length=20), nullable=False),
    sa.Column('rights_note', sa.String(length=500), nullable=False),
    sa.Column('rights_confirmed_by', sa.String(length=32), nullable=True),
    sa.Column('rights_confirmed_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('icon_asset_id', sa.String(length=32), nullable=True),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('updated_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('published_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('archived_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.CheckConstraint("distribution_rights in ('own', 'official_only')", name='ck_apps_rights'),
    sa.CheckConstraint("status in ('draft', 'reviewing', 'pending', 'published', 'unpublished', 'archived')", name='ck_apps_status'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['rights_confirmed_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('apps', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_apps_category'), ['category'], unique=False)
        batch_op.create_index('ix_apps_published_at', ['published_at'], unique=False)
        batch_op.create_index(batch_op.f('ix_apps_slug'), ['slug'], unique=True)
        batch_op.create_index('ix_apps_status_category', ['status', 'category'], unique=False)

    op.create_table('app_assets',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('app_id', sa.String(length=32), nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('filename', sa.String(length=160), nullable=False),
    sa.Column('mime', sa.String(length=60), nullable=False),
    sa.Column('size', sa.Integer(), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('storage_key', sa.String(length=200), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.CheckConstraint("kind in ('icon', 'screenshot')", name='ck_assets_kind'),
    sa.ForeignKeyConstraint(['app_id'], ['apps.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('app_assets', schema=None) as batch_op:
        batch_op.create_index('ix_app_assets_app', ['app_id', 'kind'], unique=False)
        batch_op.create_index(batch_op.f('ix_app_assets_sha256'), ['sha256'], unique=False)
    # Циклическая ссылка apps.icon_asset_id -> app_assets.id добавляется после создания обеих таблиц.
    with op.batch_alter_table('apps', schema=None) as batch_op:
        batch_op.create_foreign_key(
            'fk_apps_icon_asset', 'app_assets', ['icon_asset_id'], ['id'], ondelete='SET NULL'
        )

    op.create_table('audit_logs',
    sa.Column('seq', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('actor_user_id', sa.String(length=32), nullable=True),
    sa.Column('actor_email', sa.String(length=254), nullable=True),
    sa.Column('action', sa.String(length=80), nullable=False),
    sa.Column('entity_type', sa.String(length=50), nullable=False),
    sa.Column('entity_id', sa.String(length=64), nullable=False),
    sa.Column('details', sa.JSON(), nullable=False),
    sa.Column('ip', sa.String(length=45), nullable=True),
    sa.Column('user_agent', sa.String(length=200), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('prev_hash', sa.String(length=64), nullable=False),
    sa.Column('entry_hash', sa.String(length=64), nullable=False),
    sa.PrimaryKeyConstraint('seq')
    )
    with op.batch_alter_table('audit_logs', schema=None) as batch_op:
        batch_op.create_index('ix_audit_action', ['action', 'created_at'], unique=False)
        batch_op.create_index('ix_audit_created', ['created_at'], unique=False)
        batch_op.create_index('ix_audit_entity', ['entity_type', 'entity_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_audit_logs_actor_user_id'), ['actor_user_id'], unique=False)

    op.create_table('audit_maintenance',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    for _statement in audit_ddl.create_statements(op.get_bind().dialect.name):
        op.execute(_statement)

    op.create_table('integrations',
    sa.Column('name', sa.String(length=40), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('status', sa.String(length=30), nullable=False),
    sa.Column('config', sa.JSON(), nullable=False),
    sa.Column('secrets_enc', sa.Text(), nullable=True),
    sa.Column('account', sa.String(length=254), nullable=False),
    sa.Column('last_error', sa.String(length=500), nullable=False),
    sa.Column('connected_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('updated_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('name')
    )
    op.create_table('rate_limit_buckets',
    sa.Column('key', sa.String(length=200), nullable=False),
    sa.Column('count', sa.Integer(), nullable=False),
    sa.Column('window_start', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('blocked_until', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('worker_heartbeats',
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('last_seen_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('version', sa.String(length=40), nullable=False),
    sa.PrimaryKeyConstraint('name')
    )
    op.create_table('app_slug_redirects',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('slug', sa.String(length=64), nullable=False),
    sa.Column('app_id', sa.String(length=32), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['apps.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('app_slug_redirects', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_app_slug_redirects_app_id'), ['app_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_app_slug_redirects_slug'), ['slug'], unique=True)

    op.create_table('artifacts',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('size', sa.Integer(), nullable=False),
    sa.Column('filename', sa.String(length=160), nullable=False),
    sa.Column('content_type', sa.String(length=100), nullable=False),
    sa.Column('detected_type', sa.String(length=40), nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('state', sa.String(length=16), nullable=False),
    sa.Column('storage_key', sa.String(length=200), nullable=False),
    sa.Column('signature', sa.JSON(), nullable=False),
    sa.Column('package_info', sa.JSON(), nullable=False),
    sa.Column('av_status', sa.String(length=20), nullable=False),
    sa.Column('av_scanner', sa.String(length=60), nullable=True),
    sa.Column('av_detail', sa.String(length=300), nullable=False),
    sa.Column('av_checked_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('uploaded_by', sa.String(length=32), nullable=True),
    sa.Column('deleted_reason', sa.String(length=300), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('updated_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.CheckConstraint("av_status in ('not_configured', 'pending', 'clean', 'infected', 'error')", name='ck_artifacts_av'),
    sa.CheckConstraint("kind in ('package', 'source', 'client')", name='ck_artifacts_kind'),
    sa.CheckConstraint("state in ('quarantine', 'public', 'private', 'deleted')", name='ck_artifacts_state'),
    sa.ForeignKeyConstraint(['uploaded_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('artifacts', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_artifacts_sha256'), ['sha256'], unique=False)
        batch_op.create_index('ix_artifacts_sha_state', ['sha256', 'state'], unique=False)
        batch_op.create_index('ix_artifacts_state_kind', ['state', 'kind'], unique=False)

    op.create_table('backups',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('format_version', sa.Integer(), nullable=False),
    sa.Column('encrypted', sa.Boolean(), nullable=False),
    sa.Column('size', sa.Integer(), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('plaintext_sha256', sa.String(length=64), nullable=False),
    sa.Column('storage_key', sa.String(length=200), nullable=False),
    sa.Column('gdrive_file_id', sa.String(length=120), nullable=False),
    sa.Column('gdrive_folder_id', sa.String(length=120), nullable=False),
    sa.Column('manifest', sa.JSON(), nullable=False),
    sa.Column('includes', sa.JSON(), nullable=False),
    sa.Column('error', sa.String(length=500), nullable=False),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('uploaded_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('deleted_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status in ('creating', 'ready', 'uploading', 'uploaded', 'failed')", name='ck_backups_status'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('backups', schema=None) as batch_op:
        batch_op.create_index('ix_backups_created', ['created_at'], unique=False)

    op.create_table('data_deletion_requests',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=True),
    sa.Column('email_snapshot', sa.String(length=254), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('note', sa.String(length=500), nullable=False),
    sa.Column('requested_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('processed_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('processed_by', sa.String(length=32), nullable=True),
    sa.ForeignKeyConstraint(['processed_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('data_deletion_requests', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_data_deletion_requests_user_id'), ['user_id'], unique=False)

    op.create_table('devices',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=False),
    sa.Column('device_uid', sa.String(length=64), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('platform', sa.String(length=30), nullable=False),
    sa.Column('client_version', sa.String(length=40), nullable=False),
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('consent_version', sa.String(length=20), nullable=False),
    sa.Column('heartbeat_enabled', sa.Boolean(), nullable=False),
    sa.Column('registered_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('last_seen_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('revoked_by', sa.String(length=32), nullable=True),
    sa.ForeignKeyConstraint(['revoked_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('devices', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_devices_device_uid'), ['device_uid'], unique=True)
        batch_op.create_index('ix_devices_user', ['user_id', 'revoked_at'], unique=False)

    op.create_table('favorites',
    sa.Column('user_id', sa.String(length=32), nullable=False),
    sa.Column('app_id', sa.String(length=32), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['app_id'], ['apps.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'app_id')
    )
    op.create_table('groups',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('description', sa.String(length=300), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('invites',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=False),
    sa.Column('role', sa.String(length=16), nullable=False),
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('expires_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('accepted_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('invites', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_invites_email'), ['email'], unique=False)
        batch_op.create_index(batch_op.f('ix_invites_token_hash'), ['token_hash'], unique=True)

    op.create_table('jobs',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('kind', sa.String(length=40), nullable=False),
    sa.Column('payload', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('max_attempts', sa.Integer(), nullable=False),
    sa.Column('run_after', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('locked_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('locked_by', sa.String(length=80), nullable=True),
    sa.Column('last_error', sa.String(length=500), nullable=False),
    sa.Column('result', sa.JSON(), nullable=False),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('finished_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status in ('queued', 'running', 'done', 'failed')", name='ck_jobs_status'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.create_index('ix_jobs_queue', ['status', 'run_after'], unique=False)

    op.create_table('notifications',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=False),
    sa.Column('kind', sa.String(length=30), nullable=False),
    sa.Column('title', sa.String(length=160), nullable=False),
    sa.Column('body', sa.String(length=600), nullable=False),
    sa.Column('link', sa.String(length=300), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('read_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('notifications', schema=None) as batch_op:
        batch_op.create_index('ix_notifications_user', ['user_id', 'read_at', 'created_at'], unique=False)

    op.create_table('oauth_states',
    sa.Column('state', sa.String(length=64), nullable=False),
    sa.Column('purpose', sa.String(length=40), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=True),
    sa.Column('expires_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('used_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('state')
    )
    op.create_table('sessions',
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=False),
    sa.Column('csrf_token', sa.String(length=64), nullable=False),
    sa.Column('mfa_verified', sa.Boolean(), nullable=False),
    sa.Column('reauth_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('ip', sa.String(length=45), nullable=True),
    sa.Column('user_agent', sa.String(length=200), nullable=True),
    sa.Column('flash', sa.JSON(), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('last_seen_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('expires_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('sessions', schema=None) as batch_op:
        batch_op.create_index('ix_sessions_expires', ['expires_at'], unique=False)
        batch_op.create_index('ix_sessions_user', ['user_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_sessions_user_id'), ['user_id'], unique=False)

    op.create_table('settings',
    sa.Column('key', sa.String(length=80), nullable=False),
    sa.Column('value', sa.JSON(), nullable=False),
    sa.Column('updated_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('updated_by', sa.String(length=32), nullable=True),
    sa.ForeignKeyConstraint(['updated_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('build_jobs',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('app_id', sa.String(length=32), nullable=False),
    sa.Column('version', sa.String(length=60), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('source_artifact_id', sa.String(length=32), nullable=True),
    sa.Column('result_artifact_id', sa.String(length=32), nullable=True),
    sa.Column('result_filename', sa.String(length=160), nullable=False),
    sa.Column('ci_provider', sa.String(length=60), nullable=False),
    sa.Column('ci_run_url', sa.String(length=500), nullable=False),
    sa.Column('ci_message', sa.String(length=500), nullable=False),
    sa.Column('log_excerpt', sa.Text(), nullable=False),
    sa.Column('auto_publish', sa.Boolean(), nullable=False),
    sa.Column('callback_token_hash', sa.String(length=64), nullable=True),
    sa.Column('source_token_hash', sa.String(length=64), nullable=True),
    sa.Column('source_token_expires_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('requested_by', sa.String(length=32), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('started_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('finished_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status in ('queued', 'building', 'success', 'failed', 'pending_review', 'published')", name='ck_builds_status'),
    sa.ForeignKeyConstraint(['app_id'], ['apps.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['requested_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['result_artifact_id'], ['artifacts.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['source_artifact_id'], ['artifacts.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('build_jobs', schema=None) as batch_op:
        batch_op.create_index('ix_builds_app_status', ['app_id', 'status'], unique=False)

    op.create_table('group_members',
    sa.Column('group_id', sa.String(length=32), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['group_id'], ['groups.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('group_id', 'user_id')
    )
    with op.batch_alter_table('group_members', schema=None) as batch_op:
        batch_op.create_index('ix_group_members_user', ['user_id'], unique=False)

    op.create_table('registration_codes',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('code_hash', sa.String(length=64), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=False),
    sa.Column('expires_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('used_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('used_by_device_id', sa.String(length=32), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['used_by_device_id'], ['devices.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('registration_codes', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_registration_codes_code_hash'), ['code_hash'], unique=True)
        batch_op.create_index('ix_registration_codes_user', ['user_id', 'expires_at'], unique=False)

    op.create_table('versions',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('app_id', sa.String(length=32), nullable=False),
    sa.Column('version', sa.String(length=60), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('changelog', sa.Text(), nullable=False),
    sa.Column('release_date', sa.Date(), nullable=True),
    sa.Column('supported_windows', sa.JSON(), nullable=False),
    sa.Column('architectures', sa.JSON(), nullable=False),
    sa.Column('artifact_id', sa.String(length=32), nullable=True),
    sa.Column('notes', sa.Text(), nullable=False),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('updated_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('published_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status in ('draft', 'pending_review', 'published', 'unpublished')", name='ck_versions_status'),
    sa.ForeignKeyConstraint(['app_id'], ['apps.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['artifact_id'], ['artifacts.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('app_id', 'version', name='uq_versions_app_version')
    )
    with op.batch_alter_table('versions', schema=None) as batch_op:
        batch_op.create_index('ix_versions_app_status', ['app_id', 'status'], unique=False)
        batch_op.create_index(batch_op.f('ix_versions_artifact_id'), ['artifact_id'], unique=False)
        batch_op.create_index('ix_versions_published_at', ['published_at'], unique=False)

    op.create_table('assignments',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('app_id', sa.String(length=32), nullable=False),
    sa.Column('version_id', sa.String(length=32), nullable=True),
    sa.Column('user_id', sa.String(length=32), nullable=True),
    sa.Column('group_id', sa.String(length=32), nullable=True),
    sa.Column('note', sa.String(length=300), nullable=False),
    sa.Column('created_by', sa.String(length=32), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.Column('revoked_at', arc.models.UTCDateTime(timezone=True), nullable=True),
    sa.Column('revoked_by', sa.String(length=32), nullable=True),
    sa.CheckConstraint('(user_id is not null and group_id is null) or (user_id is null and group_id is not null)', name='ck_assignments_target'),
    sa.ForeignKeyConstraint(['app_id'], ['apps.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['group_id'], ['groups.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['revoked_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['version_id'], ['versions.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('assignments', schema=None) as batch_op:
        batch_op.create_index('ix_assignments_app', ['app_id', 'revoked_at'], unique=False)
        batch_op.create_index('ix_assignments_group', ['group_id', 'revoked_at'], unique=False)
        batch_op.create_index('ix_assignments_user', ['user_id', 'revoked_at'], unique=False)

    op.create_table('download_events',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=True),
    sa.Column('version_id', sa.String(length=32), nullable=False),
    sa.Column('device_id', sa.String(length=32), nullable=True),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['device_id'], ['devices.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['version_id'], ['versions.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('download_events', schema=None) as batch_op:
        batch_op.create_index('ix_download_events_user', ['user_id', 'created_at'], unique=False)

    op.create_table('install_events',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('device_id', sa.String(length=32), nullable=False),
    sa.Column('version_id', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=30), nullable=False),
    sa.Column('detail', sa.String(length=200), nullable=False),
    sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
    sa.CheckConstraint("status in ('downloaded', 'verified', 'install_started', 'installer_finished', 'failed', 'cancelled')", name='ck_install_events_status'),
    sa.ForeignKeyConstraint(['device_id'], ['devices.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['version_id'], ['versions.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('install_events', schema=None) as batch_op:
        batch_op.create_index('ix_install_events_device', ['device_id', 'created_at'], unique=False)
        batch_op.create_index('ix_install_events_version', ['version_id', 'created_at'], unique=False)



_TABLES = (
    'users',
    'apps',
    'app_assets',
    'audit_logs',
    'audit_maintenance',
    'integrations',
    'rate_limit_buckets',
    'worker_heartbeats',
    'app_slug_redirects',
    'artifacts',
    'backups',
    'data_deletion_requests',
    'devices',
    'favorites',
    'groups',
    'invites',
    'jobs',
    'notifications',
    'oauth_states',
    'sessions',
    'settings',
    'build_jobs',
    'group_members',
    'registration_codes',
    'versions',
    'assignments',
    'download_events',
    'install_events',
)


def downgrade() -> None:
    for _statement in audit_ddl.drop_statements(op.get_bind().dialect.name):
        op.execute(_statement)
    with op.batch_alter_table('apps', schema=None) as batch_op:
        batch_op.drop_constraint('fk_apps_icon_asset', type_='foreignkey')

    # Индексы удаляются вместе с таблицами. Порядок — обратный порядку создания:
    # сначала зависимые таблицы, в конце users. Внешние ключи в SQLite не проверяются,
    # но в PostgreSQL удаление родителя раньше зависимой таблицы падает.
    for _name in reversed(_TABLES):
        op.drop_table(_name)
