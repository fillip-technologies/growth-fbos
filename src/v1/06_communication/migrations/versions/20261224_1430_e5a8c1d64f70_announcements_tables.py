"""announcements tables

Adds company announcements, their recipient rows (with read/confirm/remind tracking), and
attached file metadata referencing Documents (`communication.announcement`).

Revision ID: e5a8c1d64f70
Revises: d4f7b0c53e69
Create Date: 2026-12-24 14:30:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = 'e5a8c1d64f70'
down_revision: Union[str, None] = 'd4f7b0c53e69'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ANNOUNCEMENTS = 'announcements'
RECIPIENTS = 'announcement_recipients'
FILES = 'announcement_files'


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if ANNOUNCEMENTS not in existing:
        op.create_table(
            ANNOUNCEMENTS,
            sa.Column('id', database.types.UUIDType(length=36), primary_key=True),
            sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
            sa.Column('title', sa.String(length=200), nullable=False),
            sa.Column('message', sa.Text(), nullable=False),
            sa.Column('label', sa.String(length=20), nullable=False, server_default='info'),
            sa.Column('status', sa.String(length=20), nullable=False, server_default='draft'),
            sa.Column('audience_kind', sa.String(length=20), nullable=False),
            sa.Column('audience_unit_ids', sa.JSON(), nullable=False),
            sa.Column('audience_user_ids', sa.JSON(), nullable=False),
            sa.Column('expanded_unit_ids', sa.JSON(), nullable=False),
            sa.Column('without_login_count', sa.Integer(), nullable=True),
            sa.Column('publish_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('ends_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('version', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('confirm_version', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('confirm_reset_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('edited_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('author_user_id', database.types.UUIDType(length=36), nullable=False),
            sa.Column('author_name', sa.String(length=255), nullable=False, server_default=''),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index('ix_announcements_organization_id', ANNOUNCEMENTS, ['organization_id'])
        op.create_index('ix_announcements_status', ANNOUNCEMENTS, ['status'])
        op.create_index('ix_announcements_author_user_id', ANNOUNCEMENTS, ['author_user_id'])
        op.create_index('ix_announcements_org_status_publish_at', ANNOUNCEMENTS, ['organization_id', 'status', 'publish_at'])
        op.create_index('ix_announcements_org_status_ends_at', ANNOUNCEMENTS, ['organization_id', 'status', 'ends_at'])
        op.create_index('ix_announcements_org_status_published_at', ANNOUNCEMENTS, ['organization_id', 'status', 'published_at'])

    if RECIPIENTS not in existing:
        op.create_table(
            RECIPIENTS,
            sa.Column('id', database.types.UUIDType(length=36), primary_key=True),
            sa.Column(
                'announcement_id',
                database.types.UUIDType(length=36),
                sa.ForeignKey('announcements.id', ondelete='CASCADE'),
                nullable=False,
            ),
            sa.Column('user_id', database.types.UUIDType(length=36), nullable=False),
            sa.Column('joined_later', sa.Boolean(), nullable=False, server_default='0'),
            sa.Column('notified_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('first_read_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('confirmed_version', sa.Integer(), nullable=True),
            sa.Column('last_reminded_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint('announcement_id', 'user_id', name='uq_announcement_recipients_announcement_user'),
        )
        op.create_index('ix_announcement_recipients_announcement_id', RECIPIENTS, ['announcement_id'])
        op.create_index('ix_announcement_recipients_user_id', RECIPIENTS, ['user_id'])
        op.create_index('ix_announcement_recipients_announcement_notified', RECIPIENTS, ['announcement_id', 'notified_at'])
        op.create_index('ix_announcement_recipients_announcement_joined', RECIPIENTS, ['announcement_id', 'joined_later'])

    if FILES not in existing:
        op.create_table(
            FILES,
            sa.Column('id', database.types.UUIDType(length=36), primary_key=True),
            sa.Column(
                'announcement_id',
                database.types.UUIDType(length=36),
                sa.ForeignKey('announcements.id', ondelete='CASCADE'),
                nullable=False,
            ),
            sa.Column('document_id', database.types.UUIDType(length=36), nullable=False),
            sa.Column('name', sa.String(length=255), nullable=False),
            sa.Column('mime_type', sa.String(length=100), nullable=False),
            sa.Column('size_bytes', sa.Integer(), nullable=False),
            sa.Column('sha256', sa.String(length=64), nullable=False),
            sa.Column('uploaded_by', database.types.UUIDType(length=36), nullable=False),
            sa.Column('uploaded_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column('removed_at', sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index('ix_announcement_files_announcement_id', FILES, ['announcement_id'])


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if FILES in existing:
        op.drop_table(FILES)
    if RECIPIENTS in existing:
        op.drop_table(RECIPIENTS)
    if ANNOUNCEMENTS in existing:
        op.drop_table(ANNOUNCEMENTS)
