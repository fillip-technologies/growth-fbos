"""Add vendor_credit_counters table for fiscal-year locked VCN numbering (Money R4.9).

Revision ID: d2f6b0c9e4a8
Revises: c1e5a9b8f3d7
Create Date: 2026-12-21 18:15:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "d2f6b0c9e4a8"
down_revision: Union[str, None] = "c1e5a9b8f3d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "vendor_credit_counters",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("fiscal_year", sa.String(length=20), nullable=False),
        sa.Column("last_number", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "fiscal_year", name="uq_vendor_credit_counters_org_fy"),
    )


def downgrade() -> None:
    op.drop_table("vendor_credit_counters")
