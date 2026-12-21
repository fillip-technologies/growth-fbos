"""payslip_deduction_breakdown: split pf_amount, pt_amount, tds_amount on payslips (Money plan step 4.11)

Revision ID: l7f8a9b0c1d4
Revises: k6e7f8a9b0c3
Create Date: 2026-12-21 17:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "l7f8a9b0c1d4"
down_revision: Union[str, None] = "k6e7f8a9b0c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("payslips", sa.Column("pf_amount", sa.Numeric(precision=14, scale=2), server_default="0", nullable=False))
    op.add_column("payslips", sa.Column("pt_amount", sa.Numeric(precision=14, scale=2), server_default="0", nullable=False))
    op.add_column("payslips", sa.Column("tds_amount", sa.Numeric(precision=14, scale=2), server_default="0", nullable=False))


def downgrade() -> None:
    op.drop_column("payslips", "tds_amount")
    op.drop_column("payslips", "pt_amount")
    op.drop_column("payslips", "pf_amount")
