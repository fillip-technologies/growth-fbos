"""rework to the previous performer (B7): the setting

Additive: off for every company, so rework is given out as before until a company turns it on.

Revision ID: b6d8f0a2c4e5
Revises: a4c6e8f0b2d3
Create Date: 2026-11-30 13:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b6d8f0a2c4e5'
down_revision: Union[str, None] = 'a4c6e8f0b2d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns('delivery_settings')}


def upgrade() -> None:
    if 'rework_to_previous' not in _columns():
        op.add_column('delivery_settings', sa.Column('rework_to_previous', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    if 'rework_to_previous' in _columns():
        with op.batch_alter_table('delivery_settings') as batch:
            batch.drop_column('rework_to_previous')
