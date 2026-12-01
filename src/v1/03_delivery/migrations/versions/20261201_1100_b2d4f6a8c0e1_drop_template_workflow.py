"""drop a project template version's workflow: projects no longer run workflows

A project's milestones, stages and tasks come from its template. Workflow definitions and runs
already made for projects stay in their tables; nothing new starts on a project.

Revision ID: b2d4f6a8c0e1
Revises: a1c3e5f7b9d0
Create Date: 2026-12-01 11:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b2d4f6a8c0e1'
down_revision: Union[str, None] = 'a1c3e5f7b9d0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'work_template_versions'
COLUMN = 'workflow_definition_code'


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if COLUMN in _columns():
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_column(COLUMN)


def downgrade() -> None:
    # The column comes back empty: no template starts a workflow.
    if COLUMN not in _columns():
        op.add_column(TABLE, sa.Column(COLUMN, sa.String(100), nullable=True))
