"""maker-checker (B1): the setting, who did each stage, whose work each review checked

All additive: the setting starts off for every company (behaviour as before), and stages left
and reviews made before this have no performer recorded.

Revision ID: f3b5d7e9a1c4
Revises: e7a1c3f5b9d2
Create Date: 2026-11-30 11:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'f3b5d7e9a1c4'
down_revision: Union[str, None] = 'e7a1c3f5b9d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _new_columns() -> list[tuple[str, sa.Column]]:
    return [
        ('delivery_settings', sa.Column('maker_checker', sa.Boolean(), nullable=False, server_default=sa.false())),
        ('stage_runs', sa.Column('performed_by', UUID, nullable=True)),
        ('task_reviews', sa.Column('maker_user_id', UUID, nullable=True)),
    ]


def _columns(table: str) -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    # A database a development build ran create_all on already has them, made from the same model.
    for table, column in _new_columns():
        if column.name not in _columns(table):
            op.add_column(table, column)


def downgrade() -> None:
    for table, column in reversed(_new_columns()):
        if column.name in _columns(table):
            with op.batch_alter_table(table) as batch:
                batch.drop_column(column.name)
