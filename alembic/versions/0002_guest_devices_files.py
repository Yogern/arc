"""Гостевые устройства и передача любых файлов.

Revision ID: 0002_guest_devices_files
Revises: 0001_initial
Create Date: 2026-12-04 20:10:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import arc.models  # noqa: F401 — пользовательский тип UTCDateTime

revision: str = '0002_guest_devices_files'
down_revision: str | None = '0001_initial'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Гостевая регистрация: устройство без аккаунта (код не нужен).
    with op.batch_alter_table('devices', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('is_guest', sa.Boolean(), nullable=False, server_default=sa.text('false'))
        )
        batch_op.alter_column('user_id', existing_type=sa.String(length=32), nullable=True)

    op.create_table(
        'shared_files',
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('filename', sa.String(length=160), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('size', sa.Integer(), nullable=False),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('content_type', sa.String(length=100), nullable=False),
        sa.Column('storage_key', sa.String(length=200), nullable=False),
        sa.Column('is_public', sa.Boolean(), nullable=False),
        sa.Column('downloads', sa.Integer(), nullable=False),
        sa.Column('uploaded_by_user_id', sa.String(length=32), nullable=True),
        sa.Column('uploaded_by_device_id', sa.String(length=32), nullable=True),
        sa.Column('created_at', arc.models.UTCDateTime(timezone=True), nullable=False),
        sa.Column('deleted_at', arc.models.UTCDateTime(timezone=True), nullable=True),
        sa.Column('deleted_by', sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(['deleted_by'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['uploaded_by_device_id'], ['devices.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['uploaded_by_user_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('shared_files', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_shared_files_sha256'), ['sha256'], unique=False)
        batch_op.create_index('ix_shared_files_created', ['created_at'], unique=False)
        batch_op.create_index(
            'ix_shared_files_device', ['uploaded_by_device_id', 'created_at'], unique=False
        )


def downgrade() -> None:
    op.drop_table('shared_files')
    with op.batch_alter_table('devices', schema=None) as batch_op:
        batch_op.alter_column('user_id', existing_type=sa.String(length=32), nullable=False)
        batch_op.drop_column('is_guest')
