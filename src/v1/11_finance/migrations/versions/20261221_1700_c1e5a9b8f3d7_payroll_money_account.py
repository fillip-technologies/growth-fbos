"""payroll_money_account_id: bank account for payroll disbursements (Money plan step 4.11)

Revision ID: c1e5a9b8f3d7
Revises: b0d4f8a7e2c6
Create Date: 2026-12-21 17:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "c1e5a9b8f3d7"
down_revision: Union[str, None] = "b0d4f8a7e2c6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "finance_settings",
        sa.Column("payroll_money_account_id", database.types.UUIDType(length=36), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("finance_settings", "payroll_money_account_id")
