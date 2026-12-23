"""GST set-offs: one per GSTIN per month (Money plan phase 8, step 8.5).

Revision ID: f6b0d4c8e2a5
Revises: e5a9c3b7d1f4
"""
from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision = "f6b0d4c8e2a5"
down_revision = "e5a9c3b7d1f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "gst_setoffs",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("organization_id", UUIDType, nullable=False),
        sa.Column("gstin", sa.String(20), nullable=False),
        sa.Column("period", sa.String(7), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("cash_payable", sa.Numeric(14, 2), nullable=False),
        sa.Column("created_by", UUIDType, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("organization_id", "gstin", "period", name="uq_gst_setoffs_org_gstin_period"),
    )


def downgrade() -> None:
    op.drop_table("gst_setoffs")
