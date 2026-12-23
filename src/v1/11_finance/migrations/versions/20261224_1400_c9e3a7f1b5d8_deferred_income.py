"""Deferred income for advance billing (Money plan phase 8, step 8.9).

Revision ID: c9e3a7f1b5d8
Revises: b8d2f6e0a4c7
"""
from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision = "c9e3a7f1b5d8"
down_revision = "b8d2f6e0a4c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "deferred_releases",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("organization_id", UUIDType, nullable=False),
        sa.Column("invoice_id", UUIDType, sa.ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("month", sa.String(7), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("invoice_id", "month", name="uq_deferred_releases_invoice_month"),
    )
    op.create_index("ix_deferred_releases_organization_id", "deferred_releases", ["organization_id"])
    with op.batch_alter_table("invoices") as batch:
        batch.add_column(sa.Column("deferred_amount", sa.Numeric(14, 2), nullable=True))
    with op.batch_alter_table("finance_settings") as batch:
        batch.add_column(sa.Column(
            "recognise_advance_billing_monthly", sa.Boolean(), nullable=False, server_default=sa.false(),
        ))


def downgrade() -> None:
    with op.batch_alter_table("finance_settings") as batch:
        batch.drop_column("recognise_advance_billing_monthly")
    with op.batch_alter_table("invoices") as batch:
        batch.drop_column("deferred_amount")
    op.drop_table("deferred_releases")
