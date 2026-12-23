"""notification event payload and delivery recipient type

A notification keeps what the producer sent (title, body, link, urgency, template variables, the
customer to reach) so a channel worker can build each message later, and why nothing went out
when an event was skipped. A delivery says whether it is for a staff user or a customer. Every
column is nullable or has a default, so existing rows keep working.

Revision ID: b2d5f8a31c47
Revises: a1c4e7f20b13
Create Date: 2026-12-22 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b2d5f8a31c47'
down_revision: Union[str, None] = 'a1c4e7f20b13'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NOTIFICATION_COLUMNS = [
    sa.Column('title', sa.String(length=255), nullable=True),
    sa.Column('body', sa.Text(), nullable=True),
    sa.Column('action_url', sa.String(length=512), nullable=True),
    sa.Column('urgency', sa.String(length=50), nullable=True),
    sa.Column('data', sa.JSON(), nullable=True),
    sa.Column('customer', sa.JSON(), nullable=True),
    sa.Column('skipped_reason', sa.String(length=100), nullable=True),
]


def _add_missing(table: str, columns: list[sa.Column]) -> None:
    present = {c['name'] for c in sa.inspect(op.get_bind()).get_columns(table)}
    for column in columns:
        if column.name not in present:
            op.add_column(table, column)


def upgrade() -> None:
    _add_missing('notifications', NOTIFICATION_COLUMNS)
    _add_missing(
        'deliveries',
        [sa.Column('recipient_type', sa.String(length=20), nullable=False, server_default='user')],
    )


def downgrade() -> None:
    op.drop_column('deliveries', 'recipient_type')
    for column in reversed(NOTIFICATION_COLUMNS):
        op.drop_column('notifications', column.name)
