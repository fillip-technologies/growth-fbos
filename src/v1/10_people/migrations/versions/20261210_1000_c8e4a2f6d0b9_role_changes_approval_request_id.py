"""role_changes.approval_request_id: the control request a role change waits on

Gap plan C4.5: role changes are approved through control. People still plans the steps and keeps
them as the record; control decides who may decide each one. Changes requested before this have
none and finish under People's own rules.

Revision ID: c8e4a2f6d0b9
Revises: a6c2e8f4b1d3
Create Date: 2026-12-10 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType column


revision: str = 'c8e4a2f6d0b9'
down_revision: Union[str, None] = 'a6c2e8f4b1d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'role_changes'
COLUMN = 'approval_request_id'


def _has_column() -> bool:
    return COLUMN in {c['name'] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if not _has_column():
        op.add_column(TABLE, sa.Column(COLUMN, database.types.UUIDType(length=36), nullable=True))


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_column(COLUMN)
