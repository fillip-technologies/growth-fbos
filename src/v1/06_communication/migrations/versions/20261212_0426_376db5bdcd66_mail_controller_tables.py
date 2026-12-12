"""mail controller tables

Revision ID: 376db5bdcd66
Revises: f15fdff2fd1f
Create Date: 2026-12-12 04:26:28.839633+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

import database.types


revision: str = '376db5bdcd66'
down_revision: Union[str, None] = 'f15fdff2fd1f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if 'mail_accounts' not in existing:
        op.create_table('mail_accounts',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('description', sa.String(length=255), nullable=True),
        sa.Column('host', sa.String(length=255), nullable=False),
        sa.Column('port', sa.Integer(), nullable=False),
        sa.Column('encryption', sa.String(length=10), nullable=False),
        sa.Column('username', sa.String(length=255), nullable=True),
        sa.Column('password_encrypted', sa.Text(), nullable=True),
        sa.Column('from_name', sa.String(length=255), nullable=False),
        sa.Column('from_address', sa.String(length=255), nullable=False),
        sa.Column('reply_to', sa.String(length=255), nullable=True),
        sa.Column('is_default', sa.Boolean(), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('last_tested_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_test_ok', sa.Boolean(), nullable=True),
        sa.Column('last_test_error', sa.String(length=500), nullable=True),
        sa.Column('created_by', database.types.UUIDType(length=36), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('organization_id', 'name', name='uq_mail_accounts_org_name')
        )
        op.create_index(op.f('ix_mail_accounts_organization_id'), 'mail_accounts', ['organization_id'], unique=False)
        op.create_index(op.f('ix_mail_accounts_status'), 'mail_accounts', ['status'], unique=False)
    if 'mail_account_access' not in existing:
        op.create_table('mail_account_access',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('mail_account_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('user_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('granted_by', database.types.UUIDType(length=36), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['mail_account_id'], ['mail_accounts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('mail_account_id', 'user_id', name='uq_mail_account_access_account_user')
        )
        op.create_index(op.f('ix_mail_account_access_mail_account_id'), 'mail_account_access', ['mail_account_id'], unique=False)
        op.create_index(op.f('ix_mail_account_access_organization_id'), 'mail_account_access', ['organization_id'], unique=False)
        op.create_index(op.f('ix_mail_account_access_user_id'), 'mail_account_access', ['user_id'], unique=False)
    if 'mail_messages' not in existing:
        op.create_table('mail_messages',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('mail_account_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('sent_by_user_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('source', sa.String(length=50), nullable=False),
        sa.Column('from_name', sa.String(length=255), nullable=False),
        sa.Column('from_address', sa.String(length=255), nullable=False),
        sa.Column('reply_to', sa.String(length=255), nullable=True),
        sa.Column('to_addresses', sa.JSON(), nullable=False),
        sa.Column('cc_addresses', sa.JSON(), nullable=False),
        sa.Column('bcc_addresses', sa.JSON(), nullable=False),
        sa.Column('subject', sa.String(length=255), nullable=False),
        sa.Column('body_text', sa.Text().with_variant(mysql.MEDIUMTEXT(), 'mysql'), nullable=False),
        sa.Column('body_html', sa.Text().with_variant(mysql.MEDIUMTEXT(), 'mysql'), nullable=True),
        sa.Column('attachments_meta', sa.JSON(), nullable=False),
        sa.Column('message_id', sa.String(length=255), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('error_message', sa.String(length=500), nullable=True),
        sa.Column('sent_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['mail_account_id'], ['mail_accounts.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_mail_messages_mail_account_id'), 'mail_messages', ['mail_account_id'], unique=False)
        op.create_index(op.f('ix_mail_messages_organization_id'), 'mail_messages', ['organization_id'], unique=False)
        op.create_index(op.f('ix_mail_messages_sent_at'), 'mail_messages', ['sent_at'], unique=False)
        op.create_index(op.f('ix_mail_messages_sent_by_user_id'), 'mail_messages', ['sent_by_user_id'], unique=False)
        op.create_index(op.f('ix_mail_messages_status'), 'mail_messages', ['status'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_mail_messages_status'), table_name='mail_messages')
    op.drop_index(op.f('ix_mail_messages_sent_by_user_id'), table_name='mail_messages')
    op.drop_index(op.f('ix_mail_messages_sent_at'), table_name='mail_messages')
    op.drop_index(op.f('ix_mail_messages_organization_id'), table_name='mail_messages')
    op.drop_index(op.f('ix_mail_messages_mail_account_id'), table_name='mail_messages')
    op.drop_table('mail_messages')
    op.drop_index(op.f('ix_mail_account_access_user_id'), table_name='mail_account_access')
    op.drop_index(op.f('ix_mail_account_access_organization_id'), table_name='mail_account_access')
    op.drop_index(op.f('ix_mail_account_access_mail_account_id'), table_name='mail_account_access')
    op.drop_table('mail_account_access')
    op.drop_index(op.f('ix_mail_accounts_status'), table_name='mail_accounts')
    op.drop_index(op.f('ix_mail_accounts_organization_id'), table_name='mail_accounts')
    op.drop_table('mail_accounts')
