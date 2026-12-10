"""workers auto-completion flags for employee records created from logins (ES-1)

Revision ID: e1f2a3b4c5d6
Revises: d4f7b9a1e3c5
Create Date: 2026-12-10 11:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e1f2a3b4c5d6"
down_revision: Union[str, None] = "d4f7b9a1e3c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    cols = _columns("workers")
    with op.batch_alter_table("workers") as batch:
        if "joining_date_needs_check" not in cols:
            batch.add_column(
                sa.Column("joining_date_needs_check", sa.Boolean(), nullable=False, server_default=sa.false())
            )
        if "needs_completion" not in cols:
            batch.add_column(
                sa.Column("needs_completion", sa.Boolean(), nullable=False, server_default=sa.false())
            )
        if "completion_note" not in cols:
            batch.add_column(sa.Column("completion_note", sa.Text(), nullable=True))


def downgrade() -> None:
    cols = _columns("workers")
    with op.batch_alter_table("workers") as batch:
        if "completion_note" in cols:
            batch.drop_column("completion_note")
        if "needs_completion" in cols:
            batch.drop_column("needs_completion")
        if "joining_date_needs_check" in cols:
            batch.drop_column("joining_date_needs_check")
