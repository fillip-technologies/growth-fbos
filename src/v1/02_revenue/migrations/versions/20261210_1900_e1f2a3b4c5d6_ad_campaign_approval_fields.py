"""Add approval_request_id and pending_budget_amount to ad_campaigns (AD-5).

Revision ID: e1f2a3b4c5d6
Revises: d9e4f5a6b7c8
Create Date: 2026-12-10 19:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "e1f2a3b4c5d6"
down_revision: Union[str, None] = "d9e4f5a6b7c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _columns(table: str) -> set[str]:
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    cols = _columns("ad_campaigns")
    if "approval_request_id" not in cols:
        op.add_column("ad_campaigns", sa.Column("approval_request_id", UUID, nullable=True))
    if "pending_budget_amount" not in cols:
        op.add_column("ad_campaigns", sa.Column("pending_budget_amount", sa.Numeric(15, 2), nullable=True))


def downgrade() -> None:
    cols = _columns("ad_campaigns")
    if "pending_budget_amount" in cols:
        op.drop_column("ad_campaigns", "pending_budget_amount")
    if "approval_request_id" in cols:
        op.drop_column("ad_campaigns", "approval_request_id")
