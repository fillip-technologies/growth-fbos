"""statutory_payments: TDS (challan 281), PF, ESI and PT payments (Money plan step 4.9)

Revision ID: a9c3e7f6d1b5
Revises: f8b2d6e5c0a4
Create Date: 2026-12-21 16:30:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "a9c3e7f6d1b5"
down_revision: Union[str, None] = "f8b2d6e5c0a4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "statutory_payments",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("tds_section", sa.String(length=30), nullable=True),
        sa.Column("period_month", sa.String(length=7), nullable=False),
        sa.Column("challan_no", sa.String(length=60), nullable=True),
        sa.Column("bsr_code", sa.String(length=20), nullable=True),
        sa.Column("payment_date", sa.Date(), nullable=False),
        sa.Column("paid_from_account_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("interest", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("late_fee", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("total_paid", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_statutory_payments_org_date", "statutory_payments", ["organization_id", "payment_date"], unique=False)
    op.create_index("ix_statutory_payments_org_kind", "statutory_payments", ["organization_id", "kind"], unique=False)
    op.create_index(op.f("ix_statutory_payments_organization_id"), "statutory_payments", ["organization_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_statutory_payments_organization_id"), table_name="statutory_payments")
    op.drop_index("ix_statutory_payments_org_kind", table_name="statutory_payments")
    op.drop_index("ix_statutory_payments_org_date", table_name="statutory_payments")
    op.drop_table("statutory_payments")
