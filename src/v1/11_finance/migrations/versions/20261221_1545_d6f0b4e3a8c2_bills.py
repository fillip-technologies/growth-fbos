"""bills: vendor bills, bill lines and bill counters (Money plan step 4.5)

Revision ID: d6f0b4e3a8c2
Revises: c5e9a3d2f7b1
Create Date: 2026-12-21 15:45:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "d6f0b4e3a8c2"
down_revision: Union[str, None] = "c5e9a3d2f7b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bill_counters",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("fiscal_year", sa.String(length=20), nullable=False),
        sa.Column("last_number", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "fiscal_year", name="uq_bill_counters_org_fy"),
    )

    op.create_table(
        "bills",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("vendor_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("bill_no", sa.String(length=60), nullable=False),
        sa.Column("vendor_invoice_no", sa.String(length=100), nullable=True),
        sa.Column("bill_date", sa.Date(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("place_of_supply", sa.String(length=2), nullable=True),
        sa.Column("reverse_charge", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("subtotal", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("discount_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("taxable_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("cgst_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("sgst_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("igst_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tax_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("rcm_tax_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("grand_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tds_enabled", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("tds_section", sa.String(length=30), nullable=True),
        sa.Column("tds_rate", sa.Numeric(precision=7, scale=4), nullable=False),
        sa.Column("tds_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tds_threshold_hint", sa.String(length=255), nullable=True),
        sa.Column("net_payable", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("paid_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("credit_applied", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("balance_due", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("status", sa.String(length=25), nullable=False),
        sa.Column("msme_warning", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("approval_request_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("approval_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("decided_by", database.types.UUIDType(length=36), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_comment", sa.Text(), nullable=True),
        sa.Column("document_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["vendor_id"], ["vendors.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "bill_no", name="uq_bills_org_no"),
    )
    op.create_index("ix_bills_org_status_due", "bills", ["organization_id", "status", "due_date"], unique=False)
    op.create_index("ix_bills_org_vendor", "bills", ["organization_id", "vendor_id"], unique=False)
    op.create_index(op.f("ix_bills_organization_id"), "bills", ["organization_id"], unique=False)
    op.create_index(op.f("ix_bills_status"), "bills", ["status"], unique=False)
    op.create_index(op.f("ix_bills_vendor_id"), "bills", ["vendor_id"], unique=False)

    op.create_table(
        "bill_lines",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("bill_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("line_kind", sa.String(length=20), nullable=False),
        sa.Column("ledger_account_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("expense_category_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("hsn_sac", sa.String(length=20), nullable=True),
        sa.Column("quantity", sa.Numeric(precision=14, scale=3), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("discount_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tax_category_code", sa.String(length=100), nullable=True),
        sa.Column("itc_claimable", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("work_unit_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("org_unit_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("asset_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("taxable_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("cgst_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("sgst_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("igst_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tax_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("line_total", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.ForeignKeyConstraint(["bill_id"], ["bills.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bill_lines_bill", "bill_lines", ["bill_id", "line_no"], unique=False)
    op.create_index(op.f("ix_bill_lines_asset_id"), "bill_lines", ["asset_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_bill_lines_asset_id"), table_name="bill_lines")
    op.drop_index("ix_bill_lines_bill", table_name="bill_lines")
    op.drop_table("bill_lines")
    op.drop_index(op.f("ix_bills_vendor_id"), table_name="bills")
    op.drop_index(op.f("ix_bills_status"), table_name="bills")
    op.drop_index(op.f("ix_bills_organization_id"), table_name="bills")
    op.drop_index("ix_bills_org_vendor", table_name="bills")
    op.drop_index("ix_bills_org_status_due", table_name="bills")
    op.drop_table("bills")
    op.drop_table("bill_counters")
