"""Add upi_id and upi_payee_name to finance_settings (Money plan step 7.3).

Revision ID: b6d0f4a8c2e5
Revises: a5c9e3f7b1d4
Create Date: 2026-12-22 14:30:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b6d0f4a8c2e5"
down_revision: Union[str, None] = "a5c9e3f7b1d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("finance_settings") as batch:
        batch.add_column(sa.Column("upi_id", sa.String(length=120), nullable=True))
        batch.add_column(sa.Column("upi_payee_name", sa.String(length=120), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("finance_settings") as batch:
        batch.drop_column("upi_payee_name")
        batch.drop_column("upi_id")
