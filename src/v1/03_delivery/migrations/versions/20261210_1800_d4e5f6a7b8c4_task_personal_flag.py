"""Add tasks.personal: a task someone made for themselves, kept apart from whether it has a team.

Tasks now take their assignee's home team when made without one, so "no team" no longer says a
task is personal. Existing personal tasks (no team, created by and assigned to the same person)
are marked here; their teams are filled by scripts/backfill_task_home_team.py.

Revision ID: d4e5f6a7b8c4
Revises: c3d4e5f6a7b3
Create Date: 2026-12-10 18:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d4e5f6a7b8c4"
down_revision: Union[str, Sequence[str], None] = "c3d4e5f6a7b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("tasks", schema=None) as batch:
        batch.add_column(sa.Column("personal", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.execute(
        "UPDATE tasks SET personal = TRUE "
        "WHERE owning_unit_id IS NULL AND created_by IS NOT NULL AND created_by = assignee_user_id"
    )


def downgrade() -> None:
    with op.batch_alter_table("tasks", schema=None) as batch:
        batch.drop_column("personal")
