"""Offerings' selling terms for ongoing work: billing period, timing, proration, minimum term,
notice, fee type (fixed / % of spend / spend rebilled) and what one period includes.

Revision ID: b8c9d0e1f2a4
Revises: a7b8c9d0e1f2
Create Date: 2026-12-13 18:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b8c9d0e1f2a4"
down_revision: Union[str, None] = "a7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "offerings"


def _new_columns() -> list[sa.Column]:
    return [
        sa.Column("billing_period", sa.String(10), nullable=True),
        sa.Column("bill_timing", sa.String(10), nullable=True),
        sa.Column("prorate_first_period", sa.Boolean(), nullable=True),
        sa.Column("minimum_term_periods", sa.Integer(), nullable=True),
        sa.Column("notice_days", sa.Integer(), nullable=True),
        sa.Column("fee_type", sa.String(20), nullable=False, server_default="fixed"),
        sa.Column("fee_percent", sa.Numeric(5, 2), nullable=True),
        sa.Column("minimum_fee", sa.Numeric(15, 2), nullable=True),
        sa.Column("inclusions", sa.JSON(), nullable=True),
    ]


def _existing() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    existing = _existing()
    missing = [c for c in _new_columns() if c.name not in existing]
    if not missing:
        return
    with op.batch_alter_table(TABLE) as batch:
        for column in missing:
            batch.add_column(column)
    # Offerings already sold as recurring keep billing monthly, as their payment terms do today.
    op.execute(sa.text(f"UPDATE {TABLE} SET billing_period = 'month' WHERE billing_model = 'recurring' AND billing_period IS NULL"))


def downgrade() -> None:
    existing = _existing()
    present = [c.name for c in _new_columns() if c.name in existing]
    if not present:
        return
    with op.batch_alter_table(TABLE) as batch:
        for name in present:
            batch.drop_column(name)
