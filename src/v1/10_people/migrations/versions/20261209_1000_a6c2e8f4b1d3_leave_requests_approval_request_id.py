"""leave_requests.approval_request_id: the control request a leave request waits on

Gap plan C4.3: leave is approved through control (manager, then unit head, then the leave
approvers). Requests made before this have none; theirs is raised the first time someone decides them.

Revision ID: a6c2e8f4b1d3
Revises: d9f1b3c5e7a2
Create Date: 2026-12-09 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types  # the UUIDType column


revision: str = 'a6c2e8f4b1d3'
down_revision: Union[str, None] = 'd9f1b3c5e7a2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'leave_requests'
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
