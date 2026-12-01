"""milestone boards: a project's template installs milestones with their own stage boards and tasks

Additive, all nullable: tasks.milestone_id / board_column_id / board_rank (a task's card on its
milestone's board), boards.milestone_id (a milestone's board; none: the project's board of
modules), milestones.planned_start, and on work_units the installed template version.

Revision ID: d4f6b8c0e2a3
Revises: c3e5a7b9d1f2
Create Date: 2026-12-01 13:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'd4f6b8c0e2a3'
down_revision: Union[str, None] = 'c3e5a7b9d1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)

# table -> [(column, foreign key (table, ondelete) or None, index name or None)]
ADDED = {
    'tasks': [
        (sa.Column('milestone_id', UUID, nullable=True), ('milestones', 'SET NULL'), 'ix_tasks_milestone_id'),
        (sa.Column('board_column_id', UUID, nullable=True), ('board_columns', 'SET NULL'), 'ix_tasks_board_column_id'),
        (sa.Column('board_rank', sa.String(255), nullable=True), None, None),
    ],
    'boards': [
        (sa.Column('milestone_id', UUID, nullable=True), ('milestones', 'CASCADE'), 'ix_boards_milestone_id'),
    ],
    'milestones': [
        (sa.Column('planned_start', sa.Date(), nullable=True), None, None),
    ],
    'work_units': [
        (sa.Column('installed_template_version_id', UUID, nullable=True), ('work_template_versions', 'SET NULL'), None),
        (sa.Column('template_installed_at', sa.DateTime(timezone=True), nullable=True), None, None),
        (sa.Column('template_installed_by', UUID, nullable=True), None, None),
    ],
}


def _columns(table: str) -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _foreign_key(table: str, column: str) -> str:
    return f'fk_{table}_{column}'


def upgrade() -> None:
    for table, added in ADDED.items():
        present = _columns(table)
        missing = [entry for entry in added if entry[0].name not in present]
        if not missing:
            continue
        with op.batch_alter_table(table) as batch:
            for column, foreign_key, index in missing:
                batch.add_column(column)
                if foreign_key:
                    target, ondelete = foreign_key
                    batch.create_foreign_key(_foreign_key(table, column.name), target, [column.name], ['id'], ondelete=ondelete)
                if index:
                    batch.create_index(index, [column.name])


def downgrade() -> None:
    for table, added in ADDED.items():
        present = _columns(table)
        indexes = {i['name'] for i in sa.inspect(op.get_bind()).get_indexes(table)}
        foreign_keys = {fk['name'] for fk in sa.inspect(op.get_bind()).get_foreign_keys(table)}
        dropping = [entry for entry in added if entry[0].name in present]
        if not dropping:
            continue
        with op.batch_alter_table(table) as batch:
            for column, foreign_key, index in reversed(dropping):
                # The foreign key first: MySQL keeps an index while a foreign key needs it.
                if foreign_key and _foreign_key(table, column.name) in foreign_keys:
                    batch.drop_constraint(_foreign_key(table, column.name), type_='foreignkey')
                if index and index in indexes:
                    batch.drop_index(index)
                batch.drop_column(column.name)
