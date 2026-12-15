"""The customer's purchase order / work order (sale → project plan, B4): customer_po_number and
customer_po_date on contracts and invoices. An invoice drafted for a contract copies the contract's.

Revision ID: d6e7f8a9b0c2
Revises: c5d6e7f8a9b1
Create Date: 2026-12-15 12:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d6e7f8a9b0c2"
down_revision: Union[str, None] = "c5d6e7f8a9b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("contracts", "invoices")


def _columns() -> list[sa.Column]:
    return [
        sa.Column("customer_po_number", sa.String(100), nullable=True),
        sa.Column("customer_po_date", sa.Date(), nullable=True),
    ]


def _existing(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table in TABLES:
        missing = [c for c in _columns() if c.name not in _existing(table)]
        if not missing:
            continue
        with op.batch_alter_table(table) as batch:
            for column in missing:
                batch.add_column(column)


def downgrade() -> None:
    for table in TABLES:
        present = [c.name for c in _columns() if c.name in _existing(table)]
        if not present:
            continue
        with op.batch_alter_table(table) as batch:
            for name in present:
                batch.drop_column(name)
