"""Recurring fees worked out from ad spend (B4): contract_payment_terms.fee_type / fee_percent /
minimum_fee, and finance_settings.spend_wait_days (days after a period before its spend-based fee
is drafted).

Revision ID: a3b4c5d6e7f9
Revises: f2a3b4c5d6e8
Create Date: 2026-12-13 23:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a3b4c5d6e7f9"
down_revision: Union[str, None] = "f2a3b4c5d6e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW = {
    "contract_payment_terms": [
        sa.Column("fee_type", sa.String(20), nullable=False, server_default="fixed"),
        sa.Column("fee_percent", sa.Numeric(8, 4), nullable=True),
        sa.Column("minimum_fee", sa.Numeric(15, 2), nullable=True),
    ],
    "finance_settings": [sa.Column("spend_wait_days", sa.Integer(), nullable=False, server_default="3")],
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
