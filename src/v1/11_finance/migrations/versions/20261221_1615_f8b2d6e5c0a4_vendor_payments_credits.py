"""vendor_payments_credits: bill payments, allocations, advances and vendor credits (Money plan step 4.8)

Revision ID: f8b2d6e5c0a4
Revises: e7a1c5f4b9d3
Create Date: 2026-12-21 16:15:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "f8b2d6e5c0a4"
down_revision: Union[str, None] = "e7a1c5f4b9d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "vendor_payments",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("vendor_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("payment_date", sa.Date(), nullable=False),
        sa.Column("paid_from_account_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("allocated_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("unallocated_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("initial_advance_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("mode", sa.String(length=30), nullable=False),
        sa.Column("reference", sa.String(length=120), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["vendor_id"], ["vendors.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_vendor_payments_org_date", "vendor_payments", ["organization_id", "payment_date"], unique=False)
    op.create_index("ix_vendor_payments_org_vendor", "vendor_payments", ["organization_id", "vendor_id"], unique=False)
    op.create_index(op.f("ix_vendor_payments_organization_id"), "vendor_payments", ["organization_id"], unique=False)
    op.create_index(op.f("ix_vendor_payments_vendor_id"), "vendor_payments", ["vendor_id"], unique=False)

    op.create_table(
        "vendor_payment_allocations",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("payment_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("bill_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("is_advance_application", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("applied_on", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["bill_id"], ["bills.id"]),
        sa.ForeignKeyConstraint(["payment_id"], ["vendor_payments.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_vpa_bill", "vendor_payment_allocations", ["bill_id"], unique=False)
    op.create_index("ix_vpa_payment", "vendor_payment_allocations", ["payment_id"], unique=False)

    op.create_table(
        "vendor_credits",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("vendor_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("credit_no", sa.String(length=60), nullable=False),
        sa.Column("vendor_note_no", sa.String(length=100), nullable=True),
        sa.Column("credit_date", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("taxable_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("cgst_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("sgst_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("igst_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tax_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("grand_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("applied_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("refunded_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("unapplied_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["vendor_id"], ["vendors.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_vendor_credits_org_date", "vendor_credits", ["organization_id", "credit_date"], unique=False)
    op.create_index("ix_vendor_credits_org_vendor", "vendor_credits", ["organization_id", "vendor_id"], unique=False)
    op.create_index(op.f("ix_vendor_credits_organization_id"), "vendor_credits", ["organization_id"], unique=False)
    op.create_index(op.f("ix_vendor_credits_vendor_id"), "vendor_credits", ["vendor_id"], unique=False)

    op.create_table(
        "vendor_credit_lines",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("vendor_credit_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("ledger_account_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("taxable_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("cgst_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("sgst_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("igst_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("itc_claimable", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("work_unit_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("org_unit_id", database.types.UUIDType(length=36), nullable=True),
        sa.ForeignKeyConstraint(["vendor_credit_id"], ["vendor_credits.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_vcl_credit", "vendor_credit_lines", ["vendor_credit_id", "line_no"], unique=False)

    op.create_table(
        "vendor_credit_applications",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("vendor_credit_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("bill_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("applied_on", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["bill_id"], ["bills.id"]),
        sa.ForeignKeyConstraint(["vendor_credit_id"], ["vendor_credits.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_vca_bill", "vendor_credit_applications", ["bill_id"], unique=False)
    op.create_index("ix_vca_credit", "vendor_credit_applications", ["vendor_credit_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_vca_credit", table_name="vendor_credit_applications")
    op.drop_index("ix_vca_bill", table_name="vendor_credit_applications")
    op.drop_table("vendor_credit_applications")
    op.drop_index("ix_vcl_credit", table_name="vendor_credit_lines")
    op.drop_table("vendor_credit_lines")
    op.drop_index(op.f("ix_vendor_credits_vendor_id"), table_name="vendor_credits")
    op.drop_index(op.f("ix_vendor_credits_organization_id"), table_name="vendor_credits")
    op.drop_index("ix_vendor_credits_org_vendor", table_name="vendor_credits")
    op.drop_index("ix_vendor_credits_org_date", table_name="vendor_credits")
    op.drop_table("vendor_credits")
    op.drop_index("ix_vpa_payment", table_name="vendor_payment_allocations")
    op.drop_index("ix_vpa_bill", table_name="vendor_payment_allocations")
    op.drop_table("vendor_payment_allocations")
    op.drop_index(op.f("ix_vendor_payments_vendor_id"), table_name="vendor_payments")
    op.drop_index(op.f("ix_vendor_payments_organization_id"), table_name="vendor_payments")
    op.drop_index("ix_vendor_payments_org_vendor", table_name="vendor_payments")
    op.drop_index("ix_vendor_payments_org_date", table_name="vendor_payments")
    op.drop_table("vendor_payments")
