"""Add finance_settings.subscription_renewal_task_days (days before a client subscription's renewal
date that its renewal task appears; 0 = no task).

Revision ID: a7b8c9d0e1f2
Revises: f2a3b4c5d6e7
Create Date: 2026-12-13 10:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, None] = "f2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMN = "subscription_renewal_task_days"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("finance_settings")}


def upgrade() -> None:
    if COLUMN in _columns():
        return
    with op.batch_alter_table("finance_settings") as batch:
        batch.add_column(sa.Column(COLUMN, sa.Integer(), nullable=False, server_default="15"))


def downgrade() -> None:
    if COLUMN not in _columns():
        return
    with op.batch_alter_table("finance_settings") as batch:
        batch.drop_column(COLUMN)
