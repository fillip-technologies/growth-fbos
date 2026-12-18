"""Add task_edits: the log of changes to a task's details.

Revision ID: a3b4c5d6e7f3
Revises: f2a3b4c5d6e2
Create Date: 2026-12-18 10:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "a3b4c5d6e7f3"
down_revision: Union[str, None] = "f2a3b4c5d6e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "task_edits" not in inspector.get_table_names():
        op.create_table(
            "task_edits",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("task_id", UUID, sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
            sa.Column("edited_by", UUID, nullable=True),
            sa.Column("changes", sa.JSON(), nullable=False),
            sa.Column("edited_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if "ix_task_edits_task_id" not in {idx["name"] for idx in inspector.get_indexes("task_edits")}:
        op.create_index("ix_task_edits_task_id", "task_edits", ["task_id"])


def downgrade() -> None:
    op.drop_index("ix_task_edits_task_id", table_name="task_edits")
    op.drop_table("task_edits")
