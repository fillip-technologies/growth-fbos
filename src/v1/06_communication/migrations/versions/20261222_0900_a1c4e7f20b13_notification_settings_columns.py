"""notification settings columns

One setting per organization per event lives on notification_rules: the channels for staff and
for the customer, a fallback channel, the recipients, a lock, and who changed it last. Older
rows keep working (every new column is nullable; NULL means "catalog default").

The unique key (organization_id, event_type) needs one rule per event. If an organization
already has several rules for the same event, this migration stops with a list of them and
changes no rows: delete or merge those rules, then run it again.

Revision ID: a1c4e7f20b13
Revises: 376db5bdcd66
Create Date: 2026-12-22 09:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = 'a1c4e7f20b13'
down_revision: Union[str, None] = '376db5bdcd66'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'notification_rules'
UNIQUE = 'uq_notification_rules_org_event'


def upgrade() -> None:
    bind = op.get_bind()
    columns = {c['name'] for c in sa.inspect(bind).get_columns(TABLE)}
    new_columns = [
        sa.Column('staff_channels', sa.JSON(), nullable=True),
        sa.Column('customer_channels', sa.JSON(), nullable=True),
        sa.Column('fallback_channel', sa.String(length=50), nullable=True),
        sa.Column('recipients', sa.JSON(), nullable=True),
        sa.Column('locked', sa.Boolean(), nullable=True),
        sa.Column('updated_by', database.types.UUIDType(length=36), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
    ]
    for column in new_columns:
        if column.name not in columns:
            op.add_column(TABLE, column)

    inspector = sa.inspect(bind)
    existing = {u['name'] for u in inspector.get_unique_constraints(TABLE)} | {i['name'] for i in inspector.get_indexes(TABLE)}
    if UNIQUE in existing:
        return
    rows = bind.execute(
        sa.text(f'SELECT organization_id, event_type, COUNT(*) FROM {TABLE} GROUP BY organization_id, event_type HAVING COUNT(*) > 1')
    ).fetchall()
    if rows:
        listed = '; '.join(f'organization {org} / event {event} ({count} rules)' for org, event, count in rows)
        raise RuntimeError(
            f'Cannot add the unique key to {TABLE}: these organizations have several rules for one event: {listed}. '
            'Delete or merge the extra rules, then run the migration again. Nothing was deleted.'
        )
    op.create_index(UNIQUE, TABLE, ['organization_id', 'event_type'], unique=True)


def downgrade() -> None:
    op.drop_index(UNIQUE, table_name=TABLE)
    for name in ('updated_at', 'updated_by', 'locked', 'recipients', 'fallback_channel', 'customer_channels', 'staff_channels'):
        op.drop_column(TABLE, name)
