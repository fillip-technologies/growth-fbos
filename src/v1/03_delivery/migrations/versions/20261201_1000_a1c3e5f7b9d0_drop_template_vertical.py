"""drop a project template's vertical: the company structure scopes projects, not templates

A template's vertical only pre-filled a new project's vertical when none was chosen (the owning
team's verticals usually had by then) and filtered nothing. Projects keep their own vertical.

Revision ID: a1c3e5f7b9d0
Revises: f0b2d4e6a8c9
Create Date: 2026-12-01 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'a1c3e5f7b9d0'
down_revision: Union[str, None] = 'f0b2d4e6a8c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'work_templates'
COLUMN = 'vertical_id'
INDEX = 'ix_work_templates_vertical_id'


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def _indexes() -> set[str]:
    return {index['name'] for index in sa.inspect(op.get_bind()).get_indexes(TABLE)}


def upgrade() -> None:
    if INDEX in _indexes():
        op.drop_index(INDEX, table_name=TABLE)
    if COLUMN in _columns():
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_column(COLUMN)


def downgrade() -> None:
    # The column comes back empty: every template is for any vertical, as an unset one was.
    if COLUMN not in _columns():
        op.add_column(TABLE, sa.Column(COLUMN, database.types.UUIDType(length=36), nullable=True))
    if INDEX not in _indexes():
        op.create_index(INDEX, TABLE, [COLUMN], unique=False)
