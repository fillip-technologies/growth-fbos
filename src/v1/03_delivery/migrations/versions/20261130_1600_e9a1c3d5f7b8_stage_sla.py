"""stage time limits (B13): a stage's own clock

Additive: stages get sla_minutes (none for existing ones), and stage runs remember the task's
paused minutes when they began.

Revision ID: e9a1c3d5f7b8
Revises: d8f0b2c4e6a7
Create Date: 2026-11-30 16:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e9a1c3d5f7b8'
down_revision: Union[str, None] = 'd8f0b2c4e6a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _new_columns() -> list[tuple[str, sa.Column]]:
    return [
        ('stages', sa.Column('sla_minutes', sa.Integer(), nullable=True)),
        ('stage_runs', sa.Column('paused_base', sa.Integer(), nullable=True)),
    ]


def _columns(table: str) -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, column in _new_columns():
        if column.name not in _columns(table):
            op.add_column(table, column)


def downgrade() -> None:
    for table, column in reversed(_new_columns()):
        if column.name in _columns(table):
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column.name)
