"""notification channels with encrypted credentials, and delivery fallback

A channel (WhatsApp, SMS, webhook, ...) is now one row per organization and channel type, with its
provider credentials stored encrypted. A delivery made as the fallback for another one points at it.
The unique key stops with a clear error, and changes no row, if an organization already has two
channels of one type.

Revision ID: c3e6a9b42d58
Revises: b2d5f8a31c47
Create Date: 2026-12-22 11:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = 'c3e6a9b42d58'
down_revision: Union[str, None] = 'b2d5f8a31c47'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UNIQUE = 'uq_notification_channels_org_type'


def _missing(table: str, names: list[str]) -> set[str]:
    present = {c['name'] for c in sa.inspect(op.get_bind()).get_columns(table)}
    return set(names) - present


def upgrade() -> None:
    bind = op.get_bind()
    adds = {
        'notification_channels': [
            sa.Column('credentials_encrypted', sa.Text(), nullable=True),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        ],
        'deliveries': [sa.Column('fallback_of_id', database.types.UUIDType(length=36), nullable=True)],
    }
    for table, columns in adds.items():
        missing = _missing(table, [c.name for c in columns])
        for column in columns:
            if column.name in missing:
                op.add_column(table, column)

    inspector = sa.inspect(bind)
    existing = {u['name'] for u in inspector.get_unique_constraints('notification_channels')} | {
        i['name'] for i in inspector.get_indexes('notification_channels')
    }
    if UNIQUE in existing:
        return
    rows = bind.execute(
        sa.text(
            'SELECT organization_id, channel_type, COUNT(*) FROM notification_channels '
            'GROUP BY organization_id, channel_type HAVING COUNT(*) > 1'
        )
    ).fetchall()
    if rows:
        listed = '; '.join(f'organization {org} / channel {kind} ({count} rows)' for org, kind, count in rows)
        raise RuntimeError(
            'Cannot add the unique key to notification_channels: these organizations have several channels of one '
            f'type: {listed}. Delete or merge the extra rows, then run the migration again. Nothing was deleted.'
        )
    op.create_index(UNIQUE, 'notification_channels', ['organization_id', 'channel_type'], unique=True)


def downgrade() -> None:
    op.drop_index(UNIQUE, table_name='notification_channels')
    op.drop_column('deliveries', 'fallback_of_id')
    op.drop_column('notification_channels', 'updated_at')
    op.drop_column('notification_channels', 'credentials_encrypted')
