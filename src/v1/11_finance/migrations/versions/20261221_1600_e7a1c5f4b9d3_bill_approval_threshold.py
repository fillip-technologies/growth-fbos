"""bill_approval_threshold: separate approval limit for vendor bills (Money plan step 4.6, P4-o)

Revision ID: e7a1c5f4b9d3
Revises: d6f0b4e3a8c2
Create Date: 2026-12-21 16:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e7a1c5f4b9d3"
down_revision: Union[str, None] = "d6f0b4e3a8c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "finance_settings",
        sa.Column("bill_approval_threshold", sa.Numeric(precision=14, scale=2), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("finance_settings", "bill_approval_threshold")
