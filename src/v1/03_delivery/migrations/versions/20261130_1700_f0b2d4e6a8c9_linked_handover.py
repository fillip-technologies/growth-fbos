"""linked handover (B12): mode, due date, the receiving team's task and the sender's verification

Additive: every existing handover is a "move" one, as handovers worked until now.

Revision ID: f0b2d4e6a8c9
Revises: e9a1c3d5f7b8
Create Date: 2026-11-30 17:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'f0b2d4e6a8c9'
down_revision: Union[str, None] = 'e9a1c3d5f7b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
INDEX = 'ix_handovers_child_task_id'


def _new_columns() -> list[sa.Column]:
    return [
        sa.Column('mode', sa.String(20), nullable=False, server_default='move'),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('child_task_id', UUID, nullable=True),
        sa.Column('verified_by', UUID, nullable=True),
        sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('result_note', sa.Text(), nullable=True),
    ]


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns('handovers')}


def upgrade() -> None:
    present = _columns()
    for column in _new_columns():
        if column.name not in present:
            op.add_column('handovers', column)
    if INDEX not in {i['name'] for i in sa.inspect(op.get_bind()).get_indexes('handovers')}:
        op.create_index(INDEX, 'handovers', ['child_task_id'])


def downgrade() -> None:
    if INDEX in {i['name'] for i in sa.inspect(op.get_bind()).get_indexes('handovers')}:
        op.drop_index(INDEX, table_name='handovers')
    present = _columns()
    with op.batch_alter_table('handovers') as batch:
        for column in reversed(_new_columns()):
            if column.name in present:
                batch.drop_column(column.name)
