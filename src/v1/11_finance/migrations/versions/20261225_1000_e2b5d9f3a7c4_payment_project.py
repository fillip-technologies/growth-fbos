"""A payment can name the project it was received for (data import plan, step A3).

Revision ID: e2b5d9f3a7c4
Revises: d1a4c8e2f6b3
"""
from alembic import op
import sqlalchemy as sa

import database.types

revision = "e2b5d9f3a7c4"
down_revision = "d1a4c8e2f6b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("payments") as batch:
        batch.add_column(sa.Column("work_unit_id", database.types.UUIDType(length=36), nullable=True))
        batch.create_index("ix_payments_work_unit_id", ["work_unit_id"])


def downgrade() -> None:
    with op.batch_alter_table("payments") as batch:
        batch.drop_index("ix_payments_work_unit_id")
        batch.drop_column("work_unit_id")
