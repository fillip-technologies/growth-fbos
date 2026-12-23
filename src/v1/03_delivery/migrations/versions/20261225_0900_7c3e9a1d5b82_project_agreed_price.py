"""Agreed price (before GST) and GST % on a project (data import plan, step A2).

Revision ID: 7c3e9a1d5b82
Revises: a3b4c5d6e7f3
Create Date: 2026-12-25 09:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "7c3e9a1d5b82"
down_revision: Union[str, None] = "a3b4c5d6e7f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("work_units") as batch:
        batch.add_column(sa.Column("agreed_price", sa.Numeric(15, 2), nullable=True))
        batch.add_column(sa.Column("agreed_gst_pct", sa.Numeric(5, 2), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("work_units") as batch:
        batch.drop_column("agreed_gst_pct")
        batch.drop_column("agreed_price")
