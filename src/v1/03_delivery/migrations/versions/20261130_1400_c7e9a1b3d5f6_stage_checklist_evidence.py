"""stage checklist and evidence (B6)

Additive: stages get their own checklist and required documents (none for existing ones), and a
task's checklist items may belong to a stage run (none of the existing ones do).

Revision ID: c7e9a1b3d5f6
Revises: b6d8f0a2c4e5
Create Date: 2026-11-30 14:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'c7e9a1b3d5f6'
down_revision: Union[str, None] = 'b6d8f0a2c4e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
INDEX = 'ix_checklist_items_stage_run_id'


def _new_columns() -> list[tuple[str, sa.Column]]:
    return [
        ('stages', sa.Column('checklist', sa.JSON(), nullable=True)),
        ('stages', sa.Column('evidence', sa.JSON(), nullable=True)),
        ('checklist_items', sa.Column('stage_code', sa.String(100), nullable=True)),
        ('checklist_items', sa.Column('stage_run_id', UUID, nullable=True)),
    ]


def _columns(table: str) -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {index['name'] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    # A database a development build ran create_all on already has them, made from the same model.
    for table, column in _new_columns():
        if column.name not in _columns(table):
            op.add_column(table, column)
    if INDEX not in _indexes('checklist_items'):
        op.create_index(INDEX, 'checklist_items', ['stage_run_id'])


def downgrade() -> None:
    if INDEX in _indexes('checklist_items'):
        op.drop_index(INDEX, table_name='checklist_items')
    for table, column in reversed(_new_columns()):
        if column.name in _columns(table):
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column.name)
