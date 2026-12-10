"""Add assignee_rule JSON column on tasks for role/place-based assignment (S6-3).

Revision ID: b2c3d4e5f6a2
Revises: a1b2c3d4e5f1
Create Date: 2026-12-10 15:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b2c3d4e5f6a2"
down_revision: Union[str, Sequence[str], None] = "a1b2c3d4e5f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("tasks", schema=None) as batch:
        batch.add_column(sa.Column("assignee_rule", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("tasks", schema=None) as batch:
        batch.drop_column("assignee_rule")
