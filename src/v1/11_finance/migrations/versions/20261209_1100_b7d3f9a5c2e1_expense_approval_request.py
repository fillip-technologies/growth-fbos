"""expenses.approval_request_id and approval_version: expenses approved through control

Gap plan C4.2: an expense over the organization's threshold waits on a control request. Each time
the approval rule is applied again (what was approved changed, or a rejected expense was edited)
`approval_version` moves on and a new request is raised, the old one withdrawn. Expenses that waited
before this have no request; theirs is raised the first time someone decides them.

Revision ID: b7d3f9a5c2e1
Revises: f1a2b3c4d5e6
Create Date: 2026-12-09 11:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision: str = "b7d3f9a5c2e1"
down_revision: Union[str, None] = "f1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "expenses"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    present = _columns()
    if "approval_request_id" not in present:
        op.add_column(TABLE, sa.Column("approval_request_id", UUIDType(), nullable=True))
    if "approval_version" not in present:
        op.add_column(TABLE, sa.Column("approval_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    present = _columns()
    with op.batch_alter_table(TABLE) as batch:
        for column in ("approval_version", "approval_request_id"):
            if column in present:
                batch.drop_column(column)
