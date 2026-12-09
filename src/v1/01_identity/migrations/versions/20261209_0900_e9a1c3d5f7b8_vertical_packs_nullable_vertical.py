"""vertical_packs_nullable_vertical

Make `vertical_packs.vertical_id` nullable so field sets can be created without a
vertical (C1.5) while keeping existing `vertical_id` values readable until C1.7.

Revision ID: e9a1c3d5f7b8
Revises: d8f0b2c4e6a7
Create Date: 2026-12-09 09:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = 'e9a1c3d5f7b8'
down_revision: Union[str, None] = 'd8f0b2c4e6a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('vertical_packs') as batch_op:
        batch_op.alter_column(
            'vertical_id',
            existing_type=database.types.UUIDType(length=36),
            nullable=True,
        )


def downgrade() -> None:
    # Remove/backfill any vertical-less rows if downgrading; here fails safely if null rows exist.
    with op.batch_alter_table('vertical_packs') as batch_op:
        batch_op.alter_column(
            'vertical_id',
            existing_type=database.types.UUIDType(length=36),
            nullable=False,
        )
