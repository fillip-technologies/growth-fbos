"""vendors: company vendor master owned by Money (Money plan step 4.2)

Revision ID: c5e9a3d2f7b1
Revises: b4d8f2c1e6a9
Create Date: 2026-12-21 15:30:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "c5e9a3d2f7b1"
down_revision: Union[str, None] = "b4d8f2c1e6a9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "vendors",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("code", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("vendor_type", sa.String(length=50), nullable=False),
        sa.Column("gstin", sa.String(length=20), nullable=True),
        sa.Column("state_code", sa.String(length=2), nullable=True),
        sa.Column("pan", sa.String(length=20), nullable=True),
        sa.Column("has_pan", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("default_tds_section", sa.String(length=30), nullable=True),
        sa.Column("deductee_type", sa.String(length=30), nullable=True),
        sa.Column("is_msme", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("udyam_no", sa.String(length=40), nullable=True),
        sa.Column("payment_terms_days", sa.Integer(), nullable=True),
        sa.Column("contact_name", sa.String(length=255), nullable=True),
        sa.Column("email", sa.String(length=255), nullable=True),
        sa.Column("phone", sa.String(length=50), nullable=True),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column("website", sa.String(length=512), nullable=True),
        sa.Column("ifsc", sa.String(length=20), nullable=True),
        sa.Column("account_last4", sa.String(length=4), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "code", name="uq_vendors_org_code"),
        sa.UniqueConstraint("organization_id", "name", name="uq_vendors_org_name"),
    )
    op.create_index(op.f("ix_vendors_code"), "vendors", ["code"], unique=False)
    op.create_index(op.f("ix_vendors_organization_id"), "vendors", ["organization_id"], unique=False)
    op.create_index(op.f("ix_vendors_status"), "vendors", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_vendors_status"), table_name="vendors")
    op.drop_index(op.f("ix_vendors_organization_id"), table_name="vendors")
    op.drop_index(op.f("ix_vendors_code"), table_name="vendors")
    op.drop_table("vendors")
