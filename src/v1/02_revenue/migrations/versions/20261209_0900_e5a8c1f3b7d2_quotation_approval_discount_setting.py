"""finance_settings.quotation_approval_discount_pct: the discount above which a quotation waits

Gap plan C4.4, decision A2: each organization chooses the discount (% of the subtotal) above which a
quotation is approved before it goes to the customer. Default 10 (it was a fixed 20 in code). Who
approves (the unit head up to 20%, the sales pool above) is Control's default policy.

Revision ID: e5a8c1f3b7d2
Revises: c4f7a2d9e1b8
Create Date: 2026-12-09 09:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e5a8c1f3b7d2'
down_revision: Union[str, None] = 'c4f7a2d9e1b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'finance_settings'
COLUMN = 'quotation_approval_discount_pct'


def _has_column() -> bool:
    return COLUMN in {c['name'] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if not _has_column():
        op.add_column(TABLE, sa.Column(COLUMN, sa.Numeric(5, 2), nullable=False, server_default='10'))


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_column(COLUMN)
