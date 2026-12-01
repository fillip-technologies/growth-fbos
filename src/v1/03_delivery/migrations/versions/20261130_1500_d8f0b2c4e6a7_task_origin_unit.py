"""task origin unit (B8): the team the work came from

Additive and nullable: tasks made before this have no origin recorded (it isn't guessed: a task
may have moved teams since it was made).

Revision ID: d8f0b2c4e6a7
Revises: c7e9a1b3d5f6
Create Date: 2026-11-30 15:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType columns


revision: str = 'd8f0b2c4e6a7'
down_revision: Union[str, None] = 'c7e9a1b3d5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
INDEX = 'ix_tasks_origin_unit_id'


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if 'origin_unit_id' not in {c['name'] for c in inspector.get_columns('tasks')}:
        op.add_column('tasks', sa.Column('origin_unit_id', UUID, nullable=True))
    if INDEX not in {i['name'] for i in sa.inspect(op.get_bind()).get_indexes('tasks')}:
        op.create_index(INDEX, 'tasks', ['origin_unit_id'])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if INDEX in {i['name'] for i in inspector.get_indexes('tasks')}:
        op.drop_index(INDEX, table_name='tasks')
    if 'origin_unit_id' in {c['name'] for c in sa.inspect(op.get_bind()).get_columns('tasks')}:
        with op.batch_alter_table('tasks') as batch:
            batch.drop_column('origin_unit_id')
