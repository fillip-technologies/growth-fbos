"""Recurring contract payment terms (a fee every calendar period, open-ended allowed) and the
service period each billing line covers.

Revision ID: d0e1f2a3b4c6
Revises: c9d0e1f2a3b5
Create Date: 2026-12-13 20:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d0e1f2a3b4c6"
down_revision: Union[str, None] = "c9d0e1f2a3b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW = {
    "contract_payment_terms": [
        sa.Column("billing_period", sa.String(10), nullable=True),
        sa.Column("bill_timing", sa.String(10), nullable=True),
        sa.Column("prorate", sa.Boolean(), nullable=True),
        sa.Column("quotation_line_no", sa.Integer(), nullable=True),
    ],
    "billing_schedule_lines": [
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
    ],
}


def _existing(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, columns in NEW.items():
        missing = [c for c in columns if c.name not in _existing(table)]
        if not missing:
            continue
        with op.batch_alter_table(table) as batch:
            for column in missing:
                batch.add_column(column)


def downgrade() -> None:
    for table, columns in NEW.items():
        present = [c.name for c in columns if c.name in _existing(table)]
        if not present:
            continue
        with op.batch_alter_table(table) as batch:
            for name in present:
                batch.drop_column(name)
