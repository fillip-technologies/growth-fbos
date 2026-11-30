"""recurring rules: assignee, reviewer, due date, labels, and a version for edits (B9)

Every column is added: existing rules get none of the new fields (they make tasks as before)
and version 1.

Revision ID: e7a1c3f5b9d2
Revises: c5e9a2d4f7b1
Create Date: 2026-11-30 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'e7a1c3f5b9d2'
down_revision: Union[str, None] = 'c5e9a2d4f7b1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'recurring_task_rules'
UUID = database.types.UUIDType(length=36)


def _new_columns() -> list[sa.Column]:
    return [
        sa.Column('assignee_user_id', UUID, nullable=True),
        sa.Column('reviewer_user_id', UUID, nullable=True),
        sa.Column('due_in_days', sa.Integer(), nullable=True),
        sa.Column('labels', sa.JSON(), nullable=True),
        sa.Column('version', sa.Integer(), nullable=False, server_default='1'),
    ]


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    # A database a development build ran create_all on already has them, made from the same model.
    present = _columns()
    for column in _new_columns():
        if column.name not in present:
            op.add_column(TABLE, column)


def downgrade() -> None:
    present = _columns()
    with op.batch_alter_table(TABLE) as batch:
        for column in reversed(_new_columns()):
            if column.name in present:
                batch.drop_column(column.name)
