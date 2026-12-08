"""performance: tasks.completed_by_assignee_id and tasks.original_due_at

- `completed_by_assignee_id`: who was assigned the task when it was done (services/tasks.py
  `_finished`). Done tasks are filled in from the assignment history: the assignee whose
  assignment had started and not yet ended when the task was completed. A task without such a
  record is left empty rather than credited to whoever holds it now.
- `original_due_at`: the first due date a task was given (models/task.py `_keep_first_due_date`).
  The due dates of tasks made before this aren't known, so it stays empty for them.
- An index on (organization_id, completed_at) for the performance figures' period queries.

Revision ID: b7c9e1f3a5d6
Revises: a6b8d0f2c4e5
Create Date: 2026-12-07 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'b7c9e1f3a5d6'
down_revision: Union[str, None] = 'a6b8d0f2c4e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'tasks'
INDEX = 'ix_tasks_org_completed'

# The assignee at completion: an assignment that had started by then and hadn't ended. When
# several overlap (they shouldn't), the latest one started.
_BACKFILL = sa.text(
    "UPDATE tasks SET completed_by_assignee_id = ("
    " SELECT a.user_id FROM task_assignments a"
    " WHERE a.task_id = tasks.id AND a.assignment_role = 'assignee' AND a.user_id IS NOT NULL"
    " AND a.assigned_at <= tasks.completed_at"
    " AND (a.ended_at IS NULL OR a.ended_at > tasks.completed_at)"
    " ORDER BY a.assigned_at DESC LIMIT 1"
    ") WHERE status = 'done' AND completed_at IS NOT NULL AND completed_by_assignee_id IS NULL"
)


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def _indexes() -> set[str]:
    return {index['name'] for index in sa.inspect(op.get_bind()).get_indexes(TABLE)}


def backfill(connection) -> int:
    """Credits done tasks to their assignee at completion; returns how many rows were updated."""
    return connection.execute(_BACKFILL).rowcount


def upgrade() -> None:
    columns = _columns()
    if 'completed_by_assignee_id' not in columns:
        op.add_column(TABLE, sa.Column('completed_by_assignee_id', database.types.UUIDType(length=36), nullable=True))
    if 'original_due_at' not in columns:
        op.add_column(TABLE, sa.Column('original_due_at', sa.DateTime(timezone=True), nullable=True))
    if INDEX not in _indexes():
        op.create_index(INDEX, TABLE, ['organization_id', 'completed_at'], unique=False)
    backfill(op.get_bind())


def downgrade() -> None:
    if INDEX in _indexes():
        op.drop_index(INDEX, table_name=TABLE)
    columns = _columns()
    with op.batch_alter_table(TABLE) as batch:
        for column in ('original_due_at', 'completed_by_assignee_id'):
            if column in columns:
                batch.drop_column(column)
