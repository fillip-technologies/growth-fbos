"""initial communication tables

The 11 notification, inbox and webhook tables communication started with. The shared
database already holds them, created by create_all; on such a database this revision
creates only missing tables and records itself.

Revision ID: f15fdff2fd1f
Revises: 
Create Date: 2026-12-12 04:24:59.427561+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = 'f15fdff2fd1f'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if 'device_tokens' not in existing:
        op.create_table('device_tokens',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('user_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('platform', sa.String(length=50), nullable=False),
        sa.Column('token', sa.String(length=512), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_device_tokens_organization_id'), 'device_tokens', ['organization_id'], unique=False)
        op.create_index(op.f('ix_device_tokens_token'), 'device_tokens', ['token'], unique=True)
        op.create_index(op.f('ix_device_tokens_user_id'), 'device_tokens', ['user_id'], unique=False)
    if 'notification_channels' not in existing:
        op.create_table('notification_channels',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('channel_type', sa.String(length=50), nullable=False),
        sa.Column('provider', sa.String(length=50), nullable=False),
        sa.Column('sender_identity', sa.String(length=255), nullable=False),
        sa.Column('credential_ref', sa.String(length=255), nullable=True),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_notification_channels_organization_id'), 'notification_channels', ['organization_id'], unique=False)
        op.create_index(op.f('ix_notification_channels_status'), 'notification_channels', ['status'], unique=False)
    if 'notification_preferences' not in existing:
        op.create_table('notification_preferences',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('user_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('event_category', sa.String(length=100), nullable=False),
        sa.Column('channel_type', sa.String(length=50), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('digest', sa.String(length=50), nullable=False),
        sa.Column('quiet_hours', sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_notification_preferences_organization_id'), 'notification_preferences', ['organization_id'], unique=False)
        op.create_index(op.f('ix_notification_preferences_user_id'), 'notification_preferences', ['user_id'], unique=False)
    if 'notification_rules' not in existing:
        op.create_table('notification_rules',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('code', sa.String(length=100), nullable=False),
        sa.Column('event_type', sa.String(length=100), nullable=False),
        sa.Column('condition', sa.JSON(), nullable=True),
        sa.Column('template_code', sa.String(length=100), nullable=False),
        sa.Column('recipient_selector', sa.JSON(), nullable=False),
        sa.Column('channel_types', sa.String(length=100), nullable=False),
        sa.Column('urgency', sa.String(length=50), nullable=False),
        sa.Column('digestible', sa.Boolean(), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_notification_rules_code'), 'notification_rules', ['code'], unique=False)
        op.create_index(op.f('ix_notification_rules_event_type'), 'notification_rules', ['event_type'], unique=False)
        op.create_index(op.f('ix_notification_rules_organization_id'), 'notification_rules', ['organization_id'], unique=False)
    if 'notification_templates' not in existing:
        op.create_table('notification_templates',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('code', sa.String(length=100), nullable=False),
        sa.Column('channel_type', sa.String(length=50), nullable=False),
        sa.Column('locale', sa.String(length=10), nullable=False),
        sa.Column('version_no', sa.Integer(), nullable=False),
        sa.Column('subject', sa.String(length=255), nullable=True),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('provider_template_id', sa.String(length=255), nullable=True),
        sa.Column('variables_schema', sa.JSON(), nullable=True),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_notification_templates_code'), 'notification_templates', ['code'], unique=False)
        op.create_index(op.f('ix_notification_templates_organization_id'), 'notification_templates', ['organization_id'], unique=False)
        op.create_index(op.f('ix_notification_templates_status'), 'notification_templates', ['status'], unique=False)
    if 'suppressions' not in existing:
        op.create_table('suppressions',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('channel_type', sa.String(length=50), nullable=False),
        sa.Column('address', sa.String(length=255), nullable=False),
        sa.Column('reason', sa.String(length=100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_suppressions_address'), 'suppressions', ['address'], unique=False)
        op.create_index(op.f('ix_suppressions_organization_id'), 'suppressions', ['organization_id'], unique=False)
    if 'webhook_subscriptions' not in existing:
        op.create_table('webhook_subscriptions',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('url', sa.String(length=2048), nullable=False),
        sa.Column('event_types', sa.JSON(), nullable=False),
        sa.Column('description', sa.String(length=255), nullable=True),
        sa.Column('secret', sa.String(length=255), nullable=False),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_webhook_subscriptions_organization_id'), 'webhook_subscriptions', ['organization_id'], unique=False)
        op.create_index(op.f('ix_webhook_subscriptions_status'), 'webhook_subscriptions', ['status'], unique=False)
    if 'notifications' not in existing:
        op.create_table('notifications',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('rule_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('source_event_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('event_type', sa.String(length=100), nullable=False),
        sa.Column('subject_type', sa.String(length=100), nullable=True),
        sa.Column('subject_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['rule_id'], ['notification_rules.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_notifications_event_type'), 'notifications', ['event_type'], unique=False)
        op.create_index(op.f('ix_notifications_organization_id'), 'notifications', ['organization_id'], unique=False)
        op.create_index(op.f('ix_notifications_rule_id'), 'notifications', ['rule_id'], unique=False)
        op.create_index(op.f('ix_notifications_source_event_id'), 'notifications', ['source_event_id'], unique=False)
        op.create_index(op.f('ix_notifications_subject_id'), 'notifications', ['subject_id'], unique=False)
        op.create_index(op.f('ix_notifications_subject_type'), 'notifications', ['subject_type'], unique=False)
    if 'deliveries' not in existing:
        op.create_table('deliveries',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('notification_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('user_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('address', sa.String(length=255), nullable=False),
        sa.Column('channel_type', sa.String(length=50), nullable=False),
        sa.Column('template_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.Column('provider_message_id', sa.String(length=255), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('scheduled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('delivered_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['notification_id'], ['notifications.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['template_id'], ['notification_templates.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_deliveries_notification_id'), 'deliveries', ['notification_id'], unique=False)
        op.create_index(op.f('ix_deliveries_status'), 'deliveries', ['status'], unique=False)
        op.create_index(op.f('ix_deliveries_user_id'), 'deliveries', ['user_id'], unique=False)
    if 'inbox_items' not in existing:
        op.create_table('inbox_items',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('user_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=False),
        sa.Column('notification_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('action_url', sa.String(length=512), nullable=True),
        sa.Column('subject_type', sa.String(length=100), nullable=True),
        sa.Column('subject_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('event_type', sa.String(length=100), nullable=True),
        sa.Column('urgency', sa.String(length=50), nullable=False),
        sa.Column('read_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['notification_id'], ['notifications.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_inbox_items_event_type'), 'inbox_items', ['event_type'], unique=False)
        op.create_index(op.f('ix_inbox_items_notification_id'), 'inbox_items', ['notification_id'], unique=False)
        op.create_index(op.f('ix_inbox_items_subject_id'), 'inbox_items', ['subject_id'], unique=False)
        op.create_index(op.f('ix_inbox_items_subject_type'), 'inbox_items', ['subject_type'], unique=False)
        op.create_index(op.f('ix_inbox_items_user_id'), 'inbox_items', ['user_id'], unique=False)
    if 'delivery_attempts' not in existing:
        op.create_table('delivery_attempts',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('delivery_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('attempt_no', sa.Integer(), nullable=False),
        sa.Column('attempted_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('success', sa.Boolean(), nullable=False),
        sa.Column('provider_response', sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(['delivery_id'], ['deliveries.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_delivery_attempts_delivery_id'), 'delivery_attempts', ['delivery_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_delivery_attempts_delivery_id'), table_name='delivery_attempts')
    op.drop_table('delivery_attempts')
    op.drop_index(op.f('ix_inbox_items_user_id'), table_name='inbox_items')
    op.drop_index(op.f('ix_inbox_items_subject_type'), table_name='inbox_items')
    op.drop_index(op.f('ix_inbox_items_subject_id'), table_name='inbox_items')
    op.drop_index(op.f('ix_inbox_items_notification_id'), table_name='inbox_items')
    op.drop_index(op.f('ix_inbox_items_event_type'), table_name='inbox_items')
    op.drop_table('inbox_items')
    op.drop_index(op.f('ix_deliveries_user_id'), table_name='deliveries')
    op.drop_index(op.f('ix_deliveries_status'), table_name='deliveries')
    op.drop_index(op.f('ix_deliveries_notification_id'), table_name='deliveries')
    op.drop_table('deliveries')
    op.drop_index(op.f('ix_notifications_subject_type'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_subject_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_source_event_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_rule_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_organization_id'), table_name='notifications')
    op.drop_index(op.f('ix_notifications_event_type'), table_name='notifications')
    op.drop_table('notifications')
    op.drop_index(op.f('ix_webhook_subscriptions_status'), table_name='webhook_subscriptions')
    op.drop_index(op.f('ix_webhook_subscriptions_organization_id'), table_name='webhook_subscriptions')
    op.drop_table('webhook_subscriptions')
    op.drop_index(op.f('ix_suppressions_organization_id'), table_name='suppressions')
    op.drop_index(op.f('ix_suppressions_address'), table_name='suppressions')
    op.drop_table('suppressions')
    op.drop_index(op.f('ix_notification_templates_status'), table_name='notification_templates')
    op.drop_index(op.f('ix_notification_templates_organization_id'), table_name='notification_templates')
    op.drop_index(op.f('ix_notification_templates_code'), table_name='notification_templates')
    op.drop_table('notification_templates')
    op.drop_index(op.f('ix_notification_rules_organization_id'), table_name='notification_rules')
    op.drop_index(op.f('ix_notification_rules_event_type'), table_name='notification_rules')
    op.drop_index(op.f('ix_notification_rules_code'), table_name='notification_rules')
    op.drop_table('notification_rules')
    op.drop_index(op.f('ix_notification_preferences_user_id'), table_name='notification_preferences')
    op.drop_index(op.f('ix_notification_preferences_organization_id'), table_name='notification_preferences')
    op.drop_table('notification_preferences')
    op.drop_index(op.f('ix_notification_channels_status'), table_name='notification_channels')
    op.drop_index(op.f('ix_notification_channels_organization_id'), table_name='notification_channels')
    op.drop_table('notification_channels')
    op.drop_index(op.f('ix_device_tokens_user_id'), table_name='device_tokens')
    op.drop_index(op.f('ix_device_tokens_token'), table_name='device_tokens')
    op.drop_index(op.f('ix_device_tokens_organization_id'), table_name='device_tokens')
    op.drop_table('device_tokens')
