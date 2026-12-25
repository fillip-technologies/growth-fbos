"""unlimited leave plans and half-day/short-leave fields on leave_requests

Revision ID: q2e3f4a5b6c9
Revises: p1d2e3f4a5b8
Create Date: 2026-12-25 12:30:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "q2e3f4a5b6c9"
down_revision: Union[str, None] = "p1d2e3f4a5b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The service creates missing tables when it starts, so skip columns already present.
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())

    if "leave_plans" in existing_tables:
        plan_cols = {c["name"] for c in inspector.get_columns("leave_plans")}
        if "is_unlimited" not in plan_cols:
            op.add_column(
                "leave_plans",
                sa.Column("is_unlimited", sa.Boolean(), nullable=False, server_default="0"),
            )

    if "leave_requests" in existing_tables:
        req_cols = {c["name"] for c in inspector.get_columns("leave_requests")}
        if "day_part" not in req_cols:
            op.add_column(
                "leave_requests",
                sa.Column("day_part", sa.String(length=16), nullable=False, server_default="full_day"),
            )
        if "start_time" not in req_cols:
            op.add_column("leave_requests", sa.Column("start_time", sa.Time(), nullable=True))
        if "end_time" not in req_cols:
            op.add_column("leave_requests", sa.Column("end_time", sa.Time(), nullable=True))
        if "minutes" not in req_cols:
            op.add_column("leave_requests", sa.Column("minutes", sa.Integer(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())

    if "leave_requests" in existing_tables:
        req_cols = {c["name"] for c in inspector.get_columns("leave_requests")}
        to_drop = [col for col in ("minutes", "end_time", "start_time", "day_part") if col in req_cols]
        if to_drop:
            with op.batch_alter_table("leave_requests") as batch_op:
                for col in to_drop:
                    batch_op.drop_column(col)

    if "leave_plans" in existing_tables:
        plan_cols = {c["name"] for c in inspector.get_columns("leave_plans")}
        if "is_unlimited" in plan_cols:
            with op.batch_alter_table("leave_plans") as batch_op:
                batch_op.drop_column("is_unlimited")
