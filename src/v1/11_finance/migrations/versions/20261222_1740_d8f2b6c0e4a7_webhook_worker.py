"""Add webhook worker columns and unique payment gateway id constraint (Money plan step 7.5).

Revision ID: d8f2b6c0e4a7
Revises: c7e1a5b9d3f6
Create Date: 2026-12-22 17:40:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d8f2b6c0e4a7"
down_revision: Union[str, None] = "c7e1a5b9d3f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("webhook_inbox") as batch:
        batch.add_column(sa.Column("event_type", sa.String(length=100), nullable=True))
        batch.add_column(sa.Column("attempts", sa.Integer(), server_default="0", nullable=False))
        batch.add_column(sa.Column("last_error", sa.Text(), nullable=True))
        batch.add_column(sa.Column("next_attempt_at", sa.DateTime(), nullable=True))
        batch.create_index("ix_webhook_inbox_event_type", ["event_type"], unique=False)

    with op.batch_alter_table("payments") as batch:
        batch.create_unique_constraint(
            "uq_payments_org_gateway_payment_id",
            ["organization_id", "gateway", "gateway_payment_id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("payments") as batch:
        batch.drop_constraint("uq_payments_org_gateway_payment_id", type_="unique")

    with op.batch_alter_table("webhook_inbox") as batch:
        batch.drop_index("ix_webhook_inbox_event_type")
        batch.drop_column("next_attempt_at")
        batch.drop_column("last_error")
        batch.drop_column("attempts")
        batch.drop_column("event_type")
