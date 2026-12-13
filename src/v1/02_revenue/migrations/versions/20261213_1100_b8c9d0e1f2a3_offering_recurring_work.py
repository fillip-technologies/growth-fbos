"""Add offerings.recurring_work (S-2: the work an offering is delivered as, repeating).

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-13 11:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b8c9d0e1f2a3"
down_revision: Union[str, None] = "a7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMN = "recurring_work"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("offerings")}


def upgrade() -> None:
    if COLUMN in _columns():
        return
    with op.batch_alter_table("offerings") as batch:
        batch.add_column(sa.Column(COLUMN, sa.JSON(), nullable=True))


def downgrade() -> None:
    if COLUMN not in _columns():
        return
    with op.batch_alter_table("offerings") as batch:
        batch.drop_column(COLUMN)
