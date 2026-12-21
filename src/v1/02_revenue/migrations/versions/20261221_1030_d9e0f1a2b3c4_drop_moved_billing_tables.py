"""Drop billing and tax tables moved to Money (Money plan phase 2, 2.11 / P2-g).

DEPLOY ORDER: separate deploy AFTER Money + Revenue + Gateway + Management + Insight + Delivery
and the website have run on live and the row-count check has confirmed those tables are empty.

Revision ID: d9e0f1a2b3c4
Revises: f4a5b6c7d8e0
Create Date: 2026-12-21 10:30:00.000000+00:00

Keeps `invoice_series` (for leads, quotations, market segments), `document_tax_lines` (quotation
tax lines), and `finance_settings` (CRM columns; Money-side columns are kept until the copy
command has run).
"""
import os
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision: str = "d9e0f1a2b3c4"
down_revision: Union[str, None] = "f4a5b6c7d8e0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Child tables before parents so foreign keys never block the drop on MySQL or SQLite.
DOCUMENT_TABLES = (
    "collection_followups",
    "collection_case_invoices",
    "collection_cases",
    "payment_allocations",
    "refunds",
    "tds_receivables",
    "invoice_write_offs",
    "invoice_lines",
    "payments",
    "invoices",
    "webhook_inbox",
    "accounting_exports",
)
TAX_SETUP_TABLES = (
    "tax_pack_applications",
    "tax_config_revisions",
    "tax_config_entries",
    "client_tax_profiles",
    "org_tax_registrations",
)
DROP_ORDER = DOCUMENT_TABLES + TAX_SETUP_TABLES
TAX_COPIED_ENV = "REVENUE_TAX_SETUP_COPIED"


def _non_empty(bind: sa.engine.Connection, existing: set[str], tables: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for table in tables:
        if table not in existing:
            continue
        count = int(bind.execute(sa.select(sa.func.count()).select_from(sa.table(table))).scalar_one() or 0)
        if count > 0:
            found.append(f"{table}={count}")
    return found


def upgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    # Count rows in every table before dropping anything (MySQL commits each DROP).
    doc_rows = _non_empty(bind, existing, DOCUMENT_TABLES)
    tax_rows = _non_empty(bind, existing, TAX_SETUP_TABLES)
    tax_copied = os.environ.get(TAX_COPIED_ENV) == "1"

    problems: list[str] = []
    if doc_rows:
        problems.append(f"document tables ({', '.join(doc_rows)}): these must be empty; stop")
    if tax_rows and not tax_copied:
        problems.append(
            f"tax setup tables ({', '.join(tax_rows)}): run sync_customers.py and copy_tax_setup.py --apply, "
            f"check its report shows every row already in Money, then set {TAX_COPIED_ENV}=1 for this deploy"
        )
    if problems:
        raise RuntimeError("Refusing to drop moved billing tables — " + "; ".join(problems))

    for table in DROP_ORDER:
        if table in existing:
            op.drop_table(table)


def downgrade() -> None:
    op.create_table("org_tax_registrations",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("regime_code", sa.String(40), nullable=False),
        sa.Column("registration_no", sa.String(50), nullable=False),
        sa.Column("legal_name", sa.String(512), nullable=False),
        sa.Column("trade_name", sa.String(512), nullable=True),
        sa.Column("jurisdiction_code", sa.String(20), nullable=True),
        sa.Column("registration_type", sa.String(40), nullable=False),
        sa.Column("address", sa.JSON(), nullable=True),
        sa.Column("lut_number", sa.String(100), nullable=True),
        sa.Column("lut_valid_from", sa.Date(), nullable=True),
        sa.Column("lut_valid_to", sa.Date(), nullable=True),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=True),
        sa.Column("valid_to", sa.Date(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.UniqueConstraint("organization_id", "regime_code", "registration_no", name="uq_org_tax_registrations_number"),
    )
    op.create_index("ix_org_tax_registrations_organization_id", "org_tax_registrations", ["organization_id"], unique=False)
    op.create_table("client_tax_profiles",
        sa.Column("client_id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("registration_type", sa.String(40), nullable=True),
        sa.Column("registration_no", sa.String(50), nullable=True),
        sa.Column("place_of_supply", sa.String(20), nullable=True),
        sa.Column("country", sa.String(2), nullable=True),
        sa.Column("tds_section_code", sa.String(100), nullable=True),
        sa.Column("lower_deduction_certificates", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_by", UUIDType(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_client_tax_profiles_organization_id", "client_tax_profiles", ["organization_id"], unique=False)
    op.create_table("tax_config_entries",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("code", sa.String(100), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("origin", sa.String(60), nullable=False),
        sa.Column("locally_modified", sa.Boolean(), nullable=False),
        sa.Column("created_by", UUIDType(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.UniqueConstraint("organization_id", "kind", "code", "effective_from", name="uq_tax_config_entries_key"),
    )
    op.create_index("ix_tax_config_entries_org_kind", "tax_config_entries", ["organization_id", "kind"], unique=False)
    op.create_table("tax_config_revisions",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(60), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("changed_by", UUIDType(), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", "revision", name="uq_tax_config_revisions_org_revision"),
    )
    op.create_index("ix_tax_config_revisions_organization_id", "tax_config_revisions", ["organization_id"], unique=False)
    op.create_table("tax_pack_applications",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("pack_code", sa.String(60), nullable=False),
        sa.Column("pack_version", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("applied_by", UUIDType(), nullable=True),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_tax_pack_applications_organization_id", "tax_pack_applications", ["organization_id"], unique=False)
    op.create_table("accounting_exports",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("entity_type", sa.String(100), nullable=False),
        sa.Column("entity_id", UUIDType(), nullable=False),
        sa.Column("target_system", sa.String(100), nullable=False),
        sa.Column("status", sa.String(50), nullable=False),
        sa.Column("exported_at", sa.DateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
    )
    op.create_index("ix_accounting_exports_entity_id", "accounting_exports", ["entity_id"], unique=False)
    op.create_index("ix_accounting_exports_organization_id", "accounting_exports", ["organization_id"], unique=False)
    op.create_index("ix_accounting_exports_status", "accounting_exports", ["status"], unique=False)
    op.create_table("webhook_inbox",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("provider", sa.String(100), nullable=False),
        sa.Column("provider_event_id", sa.String(255), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("received_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("processed_at", sa.DateTime(), nullable=True),
        sa.Column("status", sa.String(50), nullable=False),
    )
    op.create_index("ix_webhook_inbox_provider", "webhook_inbox", ["provider"], unique=False)
    op.create_index("ix_webhook_inbox_provider_event_id", "webhook_inbox", ["provider_event_id"], unique=True)
    op.create_index("ix_webhook_inbox_status", "webhook_inbox", ["status"], unique=False)
    op.create_table("invoices",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("series_id", UUIDType(), nullable=True),
        sa.Column("original_invoice_id", UUIDType(), nullable=True),
        sa.Column("invoice_no", sa.String(100), nullable=True),
        sa.Column("doc_type", sa.String(50), nullable=False),
        sa.Column("context_id", UUIDType(), nullable=True),
        sa.Column("contract_id", UUIDType(), nullable=True),
        sa.Column("work_unit_id", UUIDType(), nullable=True),
        sa.Column("service_period_start", sa.Date(), nullable=True),
        sa.Column("service_period_end", sa.Date(), nullable=True),
        sa.Column("client_id", UUIDType(), nullable=False),
        sa.Column("issue_date", sa.Date(), nullable=True),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("supplier_gstin", sa.String(20), nullable=False),
        sa.Column("recipient_gstin", sa.String(20), nullable=True),
        sa.Column("place_of_supply", sa.String(100), nullable=False),
        sa.Column("reverse_charge", sa.Boolean(), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.Column("exchange_rate", sa.Numeric(12, 6), nullable=False),
        sa.Column("taxable_total", sa.Numeric(15, 2), nullable=False),
        sa.Column("igst_total", sa.Numeric(15, 2), nullable=False),
        sa.Column("cgst_total", sa.Numeric(15, 2), nullable=False),
        sa.Column("sgst_total", sa.Numeric(15, 2), nullable=False),
        sa.Column("grand_total", sa.Numeric(15, 2), nullable=False),
        sa.Column("amount_settled", sa.Numeric(15, 2), nullable=False),
        sa.Column("balance_due", sa.Numeric(15, 2), nullable=False),
        sa.Column("status", sa.String(50), nullable=False),
        sa.Column("irn", sa.String(100), nullable=True),
        sa.Column("ack_no", sa.String(50), nullable=True),
        sa.Column("signed_at", sa.DateTime(), nullable=True),
        sa.Column("pdf_document_id", UUIDType(), nullable=True),
        sa.Column("issued_by", UUIDType(), nullable=True),
        sa.Column("client_snapshot", sa.JSON(), nullable=True),
        sa.Column("tax_registration_id", UUIDType(), nullable=True),
        sa.Column("supplier_snapshot", sa.JSON(), nullable=True),
        sa.Column("supply_type", sa.String(20), nullable=True),
        sa.Column("tax_point_date", sa.Date(), nullable=True),
        sa.Column("round_off", sa.Numeric(15, 2), nullable=False),
        sa.Column("config_revision", sa.Integer(), nullable=True),
        sa.Column("tax_notes", sa.JSON(), nullable=True),
        sa.Column("withholding", sa.JSON(), nullable=True),
        sa.Column("expected_withholding", sa.Numeric(15, 2), nullable=False),
        sa.Column("credited_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("written_off_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("schedule_line_id", UUIDType(), nullable=True),
        sa.Column("note_reason", sa.String(40), nullable=True),
        sa.Column("note_text", sa.Text(), nullable=True),
        sa.Column("deadline_override_reason", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("converted_to_id", UUIDType(), nullable=True),
        sa.Column("converted_from_id", UUIDType(), nullable=True),
        sa.Column("customer_po_number", sa.String(100), nullable=True),
        sa.Column("customer_po_date", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["original_invoice_id"], ["invoices.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["series_id"], ["invoice_series.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("irn"),
        sa.UniqueConstraint("schedule_line_id", name="uq_invoices_schedule_line_id"),
        sa.UniqueConstraint("organization_id", "supplier_gstin", "invoice_no", name="uq_invoices_org_gstin_invoice_no"),
    )
    op.create_index("ix_invoices_client_id", "invoices", ["client_id"], unique=False)
    op.create_index("ix_invoices_context_id", "invoices", ["context_id"], unique=False)
    op.create_index("ix_invoices_contract_id", "invoices", ["contract_id"], unique=False)
    op.create_index("ix_invoices_converted_from_id", "invoices", ["converted_from_id"], unique=False)
    op.create_index("ix_invoices_doc_type", "invoices", ["doc_type"], unique=False)
    op.create_index("ix_invoices_invoice_no", "invoices", ["invoice_no"], unique=False)
    op.create_index("ix_invoices_organization_id", "invoices", ["organization_id"], unique=False)
    op.create_index("ix_invoices_status", "invoices", ["status"], unique=False)
    op.create_index("ix_invoices_tax_registration_id", "invoices", ["tax_registration_id"], unique=False)
    op.create_table("payments",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("client_id", UUIDType(), nullable=False),
        sa.Column("receipt_no", sa.String(100), nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.Column("method", sa.String(50), nullable=False),
        sa.Column("gateway", sa.String(50), nullable=True),
        sa.Column("gateway_payment_id", sa.String(255), nullable=True),
        sa.Column("bank_reference", sa.String(255), nullable=True),
        sa.Column("charges", sa.Numeric(15, 2), nullable=False),
        sa.Column("tds_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("unapplied_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("status", sa.String(50), nullable=False),
        sa.Column("recorded_by", UUIDType(), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.UniqueConstraint("organization_id", "receipt_no", name="uq_payments_org_receipt_no"),
    )
    op.create_index("ix_payments_client_id", "payments", ["client_id"], unique=False)
    op.create_index("ix_payments_gateway_payment_id", "payments", ["gateway_payment_id"], unique=False)
    op.create_index("ix_payments_organization_id", "payments", ["organization_id"], unique=False)
    op.create_index("ix_payments_receipt_no", "payments", ["receipt_no"], unique=False)
    op.create_index("ix_payments_status", "payments", ["status"], unique=False)
    op.create_table("invoice_lines",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("invoice_id", UUIDType(), nullable=False),
        sa.Column("schedule_line_id", UUIDType(), nullable=True),
        sa.Column("offering_id", UUIDType(), nullable=True),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("hsn_code", sa.String(20), nullable=True),
        sa.Column("quantity", sa.Numeric(15, 4), nullable=False),
        sa.Column("unit_price", sa.Numeric(15, 2), nullable=False),
        sa.Column("discount", sa.Numeric(15, 2), nullable=False),
        sa.Column("taxable_value", sa.Numeric(15, 2), nullable=False),
        sa.Column("igst_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("cgst_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("sgst_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("line_total", sa.Numeric(15, 2), nullable=False),
        sa.Column("tax_category_code", sa.String(100), nullable=True),
        sa.Column("tax_rate", sa.Numeric(9, 4), nullable=True),
        sa.ForeignKeyConstraint(["schedule_line_id"], ["billing_schedule_lines.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_invoice_lines_invoice_id", "invoice_lines", ["invoice_id"], unique=False)
    op.create_table("invoice_write_offs",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("invoice_id", UUIDType(), nullable=False),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("written_off_on", sa.Date(), nullable=False),
        sa.Column("created_by", UUIDType(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_invoice_write_offs_invoice_id", "invoice_write_offs", ["invoice_id"], unique=False)
    op.create_index("ix_invoice_write_offs_organization_id", "invoice_write_offs", ["organization_id"], unique=False)
    op.create_table("payment_allocations",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("payment_id", UUIDType(), nullable=False),
        sa.Column("invoice_id", UUIDType(), nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("tds_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("tds_section_code", sa.String(100), nullable=True),
        sa.Column("gst_tds_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("allocated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="RESTRICT"),
    )
    op.create_index("ix_payment_allocations_invoice_id", "payment_allocations", ["invoice_id"], unique=False)
    op.create_index("ix_payment_allocations_payment_id", "payment_allocations", ["payment_id"], unique=False)
    op.create_table("tds_receivables",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("client_id", UUIDType(), nullable=False),
        sa.Column("payment_id", UUIDType(), nullable=False),
        sa.Column("allocation_id", UUIDType(), nullable=True),
        sa.Column("invoice_id", UUIDType(), nullable=True),
        sa.Column("section_code", sa.String(100), nullable=True),
        sa.Column("statute_ref", sa.String(200), nullable=True),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("deducted_on", sa.Date(), nullable=False),
        sa.Column("fiscal_year", sa.String(10), nullable=False),
        sa.Column("quarter", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("certificate_no", sa.String(100), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["allocation_id"], ["payment_allocations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_tds_receivables_client_id", "tds_receivables", ["client_id"], unique=False)
    op.create_index("ix_tds_receivables_invoice_id", "tds_receivables", ["invoice_id"], unique=False)
    op.create_index("ix_tds_receivables_organization_id", "tds_receivables", ["organization_id"], unique=False)
    op.create_index("ix_tds_receivables_payment_id", "tds_receivables", ["payment_id"], unique=False)
    op.create_index("ix_tds_receivables_status", "tds_receivables", ["status"], unique=False)
    op.create_table("refunds",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("payment_id", UUIDType(), nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("gateway_refund_id", sa.String(255), nullable=True),
        sa.Column("status", sa.String(50), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"], ondelete="RESTRICT"),
    )
    op.create_index("ix_refunds_gateway_refund_id", "refunds", ["gateway_refund_id"], unique=False)
    op.create_index("ix_refunds_payment_id", "refunds", ["payment_id"], unique=False)
    op.create_index("ix_refunds_status", "refunds", ["status"], unique=False)
    op.create_table("collection_cases",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("client_id", UUIDType(), nullable=False),
        sa.Column("owner_user_id", UUIDType(), nullable=False),
        sa.Column("status", sa.String(50), nullable=False),
        sa.Column("dunning_level", sa.Integer(), nullable=False),
        sa.Column("total_overdue", sa.Numeric(15, 2), nullable=False),
        sa.Column("initiated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("promised_date", sa.Date(), nullable=True),
        sa.Column("promised_amount", sa.Numeric(15, 2), nullable=True),
    )
    op.create_index("ix_collection_cases_client_id", "collection_cases", ["client_id"], unique=False)
    op.create_index("ix_collection_cases_organization_id", "collection_cases", ["organization_id"], unique=False)
    op.create_index("ix_collection_cases_owner_user_id", "collection_cases", ["owner_user_id"], unique=False)
    op.create_index("ix_collection_cases_status", "collection_cases", ["status"], unique=False)
    op.create_table("collection_case_invoices",
        sa.Column("case_id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("invoice_id", UUIDType(), nullable=False, primary_key=True),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["case_id"], ["collection_cases.id"], ondelete="CASCADE"),
    )
    op.create_table("collection_followups",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("case_id", UUIDType(), nullable=False),
        sa.Column("channel", sa.String(50), nullable=False),
        sa.Column("by_user_id", UUIDType(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("outcome", sa.String(255), nullable=True),
        sa.Column("followed_up_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["case_id"], ["collection_cases.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_collection_followups_case_id", "collection_followups", ["case_id"], unique=False)
