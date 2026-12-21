"""expense_vendor_gst_split: optional vendor_id and gst_split on expenses (Money plan step 4.10, P4-k)

Revision ID: b0d4f8a7e2c6
Revises: a9c3e7f6d1b5
Create Date: 2026-12-21 16:45:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "b0d4f8a7e2c6"
down_revision: Union[str, None] = "a9c3e7f6d1b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("expenses", sa.Column("vendor_id", database.types.UUIDType(length=36), nullable=True))
    op.add_column("expenses", sa.Column("gst_split", sa.String(length=10), nullable=True))
    op.create_index(op.f("ix_expenses_vendor_id"), "expenses", ["vendor_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_expenses_vendor_id"), table_name="expenses")
    op.drop_column("expenses", "gst_split")
    op.drop_column("expenses", "vendor_id")
