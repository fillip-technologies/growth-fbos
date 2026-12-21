"""Add subscriptions, recurring bills, and subscription_id on invoice/bill lines (Money plan step 5.1).

Revision ID: e3a7c1d5f9b2
Revises: d2f6b0c9e4a8
Create Date: 2026-12-21 19:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "e3a7c1d5f9b2"
down_revision: Union[str, None] = "d2f6b0c9e4a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "subscriptions",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("customer_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("source", sa.String(length=20), server_default="manual", nullable=False),
        sa.Column("contract_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("vendor_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("category", sa.String(length=120), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("reference_no", sa.String(length=255), nullable=True),
        sa.Column("managed_by", sa.String(length=20), server_default="us", nullable=False),
        sa.Column("billing", sa.String(length=20), server_default="invoice", nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column("period", sa.String(length=20), server_default="month", nullable=False),
        sa.Column("bill_timing", sa.String(length=20), server_default="advance", nullable=False),
        sa.Column("prorate_first_period", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("next_bill_date", sa.Date(), nullable=True),
        sa.Column("billed_through", sa.Date(), nullable=True),
        sa.Column("renewal_date", sa.Date(), nullable=True),
        sa.Column("auto_renew", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("reminder_days", sa.Integer(), nullable=True),
        sa.Column("renewal_reminded_for", sa.Date(), nullable=True),
        sa.Column("uplift_percent", sa.Numeric(precision=7, scale=4), server_default="0.0000", nullable=False),
        sa.Column("minimum_term_periods", sa.Integer(), nullable=True),
        sa.Column("notice_days", sa.Integer(), nullable=True),
        sa.Column("cost_amount", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("cost_period", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("attributes", sa.JSON(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("owner_user_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["vendor_id"], ["vendors.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_subscriptions_org_next_bill", "subscriptions", ["organization_id", "next_bill_date"], unique=False)
    op.create_index("ix_subscriptions_org_renewal", "subscriptions", ["organization_id", "renewal_date"], unique=False)
    op.create_index("ix_subscriptions_org_status", "subscriptions", ["organization_id", "status"], unique=False)
    op.create_index(op.f("ix_subscriptions_contract_id"), "subscriptions", ["contract_id"], unique=False)
    op.create_index(op.f("ix_subscriptions_customer_id"), "subscriptions", ["customer_id"], unique=False)
    op.create_index(op.f("ix_subscriptions_organization_id"), "subscriptions", ["organization_id"], unique=False)
    op.create_index(op.f("ix_subscriptions_vendor_id"), "subscriptions", ["vendor_id"], unique=False)

    op.create_table(
        "subscription_items",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("subscription_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("offering_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("hsn_sac", sa.String(length=20), nullable=True),
        sa.Column("quantity", sa.Numeric(precision=14, scale=3), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tax_category_code", sa.String(length=100), nullable=True),
        sa.ForeignKeyConstraint(["subscription_id"], ["subscriptions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_subscription_items_sub", "subscription_items", ["subscription_id", "line_no"], unique=False)

    op.create_table(
        "subscription_periods",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("subscription_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("invoice_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="invoiced", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["subscription_id"], ["subscriptions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("subscription_id", "period_start", name="uq_subscription_periods_sub_start"),
    )
    op.create_index(op.f("ix_subscription_periods_invoice_id"), "subscription_periods", ["invoice_id"], unique=False)
    op.create_index(op.f("ix_subscription_periods_subscription_id"), "subscription_periods", ["subscription_id"], unique=False)

    op.create_table(
        "subscription_charges",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("subscription_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("offering_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=14, scale=3), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tax_category_code", sa.String(length=100), nullable=True),
        sa.Column("period_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["period_id"], ["subscription_periods.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["subscription_id"], ["subscriptions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_subscription_charges_sub", "subscription_charges", ["subscription_id"], unique=False)
    op.create_index(op.f("ix_subscription_charges_period_id"), "subscription_charges", ["period_id"], unique=False)

    op.create_table(
        "recurring_bills",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("vendor_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column("period", sa.String(length=20), server_default="month", nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("next_bill_date", sa.Date(), nullable=True),
        sa.Column("due_days", sa.Integer(), server_default="0", nullable=False),
        sa.Column("paid_from_account_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["vendor_id"], ["vendors.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_recurring_bills_org_next_bill", "recurring_bills", ["organization_id", "next_bill_date"], unique=False)
    op.create_index("ix_recurring_bills_org_status", "recurring_bills", ["organization_id", "status"], unique=False)
    op.create_index(op.f("ix_recurring_bills_organization_id"), "recurring_bills", ["organization_id"], unique=False)
    op.create_index(op.f("ix_recurring_bills_vendor_id"), "recurring_bills", ["vendor_id"], unique=False)

    op.create_table(
        "recurring_bill_lines",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("recurring_bill_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("ledger_account_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("expense_category_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("hsn_sac", sa.String(length=20), nullable=True),
        sa.Column("quantity", sa.Numeric(precision=14, scale=3), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("tax_category_code", sa.String(length=100), nullable=True),
        sa.Column("itc_claimable", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("subscription_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("work_unit_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("org_unit_id", database.types.UUIDType(length=36), nullable=True),
        sa.ForeignKeyConstraint(["recurring_bill_id"], ["recurring_bills.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["subscription_id"], ["subscriptions.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_recurring_bill_lines_rb", "recurring_bill_lines", ["recurring_bill_id", "line_no"], unique=False)
    op.create_index(op.f("ix_recurring_bill_lines_subscription_id"), "recurring_bill_lines", ["subscription_id"], unique=False)

    op.create_table(
        "recurring_bill_runs",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("recurring_bill_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=True),
        sa.Column("bill_id", database.types.UUIDType(length=36), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="created", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["recurring_bill_id"], ["recurring_bills.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("recurring_bill_id", "period_start", name="uq_recurring_bill_runs_rb_start"),
    )
    op.create_index(op.f("ix_recurring_bill_runs_bill_id"), "recurring_bill_runs", ["bill_id"], unique=False)
    op.create_index(op.f("ix_recurring_bill_runs_recurring_bill_id"), "recurring_bill_runs", ["recurring_bill_id"], unique=False)

    with op.batch_alter_table("invoice_lines") as batch:
        batch.add_column(sa.Column("subscription_id", database.types.UUIDType(length=36), nullable=True))
        batch.create_index(op.f("ix_invoice_lines_subscription_id"), ["subscription_id"], unique=False)

    with op.batch_alter_table("bill_lines") as batch:
        batch.add_column(sa.Column("subscription_id", database.types.UUIDType(length=36), nullable=True))
        batch.create_index(op.f("ix_bill_lines_subscription_id"), ["subscription_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("bill_lines") as batch:
        batch.drop_index(op.f("ix_bill_lines_subscription_id"))
        batch.drop_column("subscription_id")

    with op.batch_alter_table("invoice_lines") as batch:
        batch.drop_index(op.f("ix_invoice_lines_subscription_id"))
        batch.drop_column("subscription_id")

    op.drop_index(op.f("ix_recurring_bill_runs_recurring_bill_id"), table_name="recurring_bill_runs")
    op.drop_index(op.f("ix_recurring_bill_runs_bill_id"), table_name="recurring_bill_runs")
    op.drop_table("recurring_bill_runs")
    op.drop_index(op.f("ix_recurring_bill_lines_subscription_id"), table_name="recurring_bill_lines")
    op.drop_index("ix_recurring_bill_lines_rb", table_name="recurring_bill_lines")
    op.drop_table("recurring_bill_lines")
    op.drop_index(op.f("ix_recurring_bills_vendor_id"), table_name="recurring_bills")
    op.drop_index(op.f("ix_recurring_bills_organization_id"), table_name="recurring_bills")
    op.drop_index("ix_recurring_bills_org_status", table_name="recurring_bills")
    op.drop_index("ix_recurring_bills_org_next_bill", table_name="recurring_bills")
    op.drop_table("recurring_bills")
    op.drop_index(op.f("ix_subscription_charges_period_id"), table_name="subscription_charges")
    op.drop_index("ix_subscription_charges_sub", table_name="subscription_charges")
    op.drop_table("subscription_charges")
    op.drop_index(op.f("ix_subscription_periods_subscription_id"), table_name="subscription_periods")
    op.drop_index(op.f("ix_subscription_periods_invoice_id"), table_name="subscription_periods")
    op.drop_table("subscription_periods")
    op.drop_index("ix_subscription_items_sub", table_name="subscription_items")
    op.drop_table("subscription_items")
    op.drop_index(op.f("ix_subscriptions_vendor_id"), table_name="subscriptions")
    op.drop_index(op.f("ix_subscriptions_organization_id"), table_name="subscriptions")
    op.drop_index(op.f("ix_subscriptions_customer_id"), table_name="subscriptions")
    op.drop_index(op.f("ix_subscriptions_contract_id"), table_name="subscriptions")
    op.drop_index("ix_subscriptions_org_status", table_name="subscriptions")
    op.drop_index("ix_subscriptions_org_renewal", table_name="subscriptions")
    op.drop_index("ix_subscriptions_org_next_bill", table_name="subscriptions")
    op.drop_table("subscriptions")