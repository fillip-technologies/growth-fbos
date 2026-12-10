"""workers.attendance_code and daily_attendance.source (AI-1)

Revision ID: f1a2b3c4d5e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-10 12:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f1a2b3c4d5e7"
down_revision: Union[str, None] = "e1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("workers") as batch_op:
        batch_op.add_column(sa.Column("attendance_code", sa.String(length=50), nullable=True))
        batch_op.create_index("ix_workers_attendance_code", ["attendance_code"], unique=False)
        batch_op.create_unique_constraint(
            "uq_workers_org_attendance_code", ["organization_id", "attendance_code"]
        )

    op.add_column(
        "daily_attendance",
        sa.Column("source", sa.String(length=20), nullable=False, server_default="app"),
    )


def downgrade() -> None:
    op.drop_column("daily_attendance", "source")
    with op.batch_alter_table("workers") as batch_op:
        batch_op.drop_constraint("uq_workers_org_attendance_code", type_="unique")
        batch_op.drop_index("ix_workers_attendance_code")
        batch_op.drop_column("attendance_code")
