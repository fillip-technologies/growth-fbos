"""stage checker (B2): who checks a review stage

Additive: existing stages have none and work as before (the task's reviewer, or anyone allowed
to review).

Revision ID: a4c6e8f0b2d3
Revises: f3b5d7e9a1c4
Create Date: 2026-11-30 12:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a4c6e8f0b2d3'
down_revision: Union[str, None] = 'f3b5d7e9a1c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns() -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns('stages')}


def upgrade() -> None:
    if 'reviewer_selector' not in _columns():
        op.add_column('stages', sa.Column('reviewer_selector', sa.JSON(), nullable=True))


def downgrade() -> None:
    if 'reviewer_selector' in _columns():
        with op.batch_alter_table('stages') as batch:
            batch.drop_column('reviewer_selector')
