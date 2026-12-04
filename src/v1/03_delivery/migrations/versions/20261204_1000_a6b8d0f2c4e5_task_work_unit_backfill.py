"""tasks made before work units were inherited get their project: tasks.work_unit_id backfill

A task is found on its project by `work_unit_id`. Until now only a task about a project got
one, so these were saved without it and never showed on their project:
- a task about the project itself whose `work_unit_id` was left empty;
- a workflow stage task, made on a task that belongs to a project;
- a child task (a request), made under a project task without a subject of its own.

They take the project the way new tasks now do (services/tasks.py create_task,
services/workflow_instances.py _create_stage_tasks). A stage task or child of one of these
gets its project on a later pass, so the passes repeat until nothing changes. Only empty
`work_unit_id`s are filled, and only from the same organization.

Revision ID: a6b8d0f2c4e5
Revises: e5a7c9d1f3b4
Create Date: 2026-12-04 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a6b8d0f2c4e5'
down_revision: Union[str, None] = 'e5a7c9d1f3b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

WORK_UNIT_SUBJECT = 'work.work_unit'
TASK_SUBJECT = 'task.task'
# Deepest chain of stage or child tasks filled in; far beyond any real one.
MAX_PASSES = 20

# Each query finds (task id, its project) for tasks still without one.
_ABOUT_PROJECT = sa.text(
    "SELECT t.id, w.id FROM tasks t "
    "JOIN work_units w ON w.id = t.subject_id AND w.organization_id = t.organization_id "
    "WHERE t.work_unit_id IS NULL AND t.subject_type = :work_unit_subject"
).bindparams(work_unit_subject=WORK_UNIT_SUBJECT)
_STAGE_TASKS = sa.text(
    "SELECT t.id, s.work_unit_id FROM tasks t "
    "JOIN tasks s ON s.id = t.subject_id AND s.organization_id = t.organization_id "
    "WHERE t.work_unit_id IS NULL AND t.workflow_instance_id IS NOT NULL "
    "AND t.subject_type = :task_subject AND s.work_unit_id IS NOT NULL"
).bindparams(task_subject=TASK_SUBJECT)
_CHILD_TASKS = sa.text(
    "SELECT t.id, p.work_unit_id FROM tasks t "
    "JOIN tasks p ON p.id = t.parent_task_id AND p.organization_id = t.organization_id "
    "WHERE t.work_unit_id IS NULL AND t.subject_type IS NULL AND p.work_unit_id IS NOT NULL"
)
_SET = sa.text("UPDATE tasks SET work_unit_id = :work_unit_id WHERE id = :id AND work_unit_id IS NULL")


def backfill(connection) -> int:
    """Fills the tasks' empty work_unit_id; returns how many tasks got one."""
    filled = 0
    queries = [_ABOUT_PROJECT, _STAGE_TASKS, _CHILD_TASKS]
    for _ in range(MAX_PASSES):
        changed = 0
        for query in queries:
            rows = [{"id": task_id, "work_unit_id": work_unit_id} for task_id, work_unit_id in connection.execute(query)]
            if rows:
                connection.execute(_SET, rows)
                changed += len(rows)
        filled += changed
        if not changed:
            break
        queries = [_STAGE_TASKS, _CHILD_TASKS]  # only these depend on another task's project
    return filled


def upgrade() -> None:
    backfill(op.get_bind())


def downgrade() -> None:
    # The filled-in values are what the tasks should have had; nothing records which were filled.
    pass
