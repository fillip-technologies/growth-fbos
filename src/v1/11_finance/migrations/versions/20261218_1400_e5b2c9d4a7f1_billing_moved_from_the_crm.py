"""billing moved from the CRM: invoices, payments, receivables, collections, tax setup (Money plan phase 2)

New tables, empty on creation: invoices and their lines and tax lines, number series, payments,
allocations, refunds, TDS receivable, write-offs, collection cases, the Razorpay webhook inbox,
accounting exports, tax configuration, the organization's tax registrations, customers' tax
profiles, and `customers` (Money's copy of the CRM's customers). The money side of the billing
settings becomes columns of `finance_settings`, each with a server default, so existing rows need
nothing. Rows the CRM already holds (tax setup) are copied by `copy_billing_from_revenue.py`.

Revision ID: e5b2c9d4a7f1
Revises: c4e8a1d2f3b7
Create Date: 2026-12-18 14:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = 'e5b2c9d4a7f1'
down_revision: Union[str, None] = 'c4e8a1d2f3b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('accounting_exports',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('entity_type', sa.String(length=100), nullable=False),
    sa.Column('entity_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('target_system', sa.String(length=100), nullable=False),
    sa.Column('status', sa.String(length=50), nullable=False),
    sa.Column('exported_at', sa.DateTime(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_accounting_exports_entity_id'), 'accounting_exports', ['entity_id'], unique=False)
    op.create_index(op.f('ix_accounting_exports_organization_id'), 'accounting_exports', ['organization_id'], unique=False)
    op.create_index(op.f('ix_accounting_exports_status'), 'accounting_exports', ['status'], unique=False)
    op.create_table('collection_cases',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('client_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('owner_user_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('status', sa.String(length=50), nullable=False),
    sa.Column('dunning_level', sa.Integer(), nullable=False),
    sa.Column('total_overdue', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('initiated_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('promised_date', sa.Date(), nullable=True),
    sa.Column('promised_amount', sa.Numeric(precision=15, scale=2), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_collection_cases_client_id'), 'collection_cases', ['client_id'], unique=False)
    op.create_index(op.f('ix_collection_cases_organization_id'), 'collection_cases', ['organization_id'], unique=False)
    op.create_index(op.f('ix_collection_cases_owner_user_id'), 'collection_cases', ['owner_user_id'], unique=False)
    op.create_index(op.f('ix_collection_cases_status'), 'collection_cases', ['status'], unique=False)
    op.create_table('customers',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('code', sa.String(length=100), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('legal_name', sa.String(length=512), nullable=True),
    sa.Column('client_type', sa.String(length=50), nullable=False),
    sa.Column('country', sa.String(length=2), nullable=False),
    sa.Column('state_code', sa.String(length=2), nullable=True),
    sa.Column('pan', sa.String(length=20), nullable=True),
    sa.Column('gstin', sa.String(length=20), nullable=True),
    sa.Column('status', sa.String(length=50), nullable=False),
    sa.Column('owner_user_id', database.types.UUIDType(), nullable=True),
    sa.Column('billing_address', sa.Text(), nullable=True),
    sa.Column('source_version', sa.Integer(), nullable=False),
    sa.Column('synced_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_customers_code'), 'customers', ['code'], unique=False)
    op.create_index(op.f('ix_customers_organization_id'), 'customers', ['organization_id'], unique=False)
    op.create_table('document_tax_lines',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('document_type', sa.String(length=20), nullable=False),
    sa.Column('document_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('line_no', sa.Integer(), nullable=False),
    sa.Column('component_code', sa.String(length=40), nullable=False),
    sa.Column('label', sa.String(length=100), nullable=False),
    sa.Column('behaviour', sa.String(length=20), nullable=False),
    sa.Column('rate_code', sa.String(length=100), nullable=True),
    sa.Column('rate_percent', sa.Numeric(precision=9, scale=4), nullable=False),
    sa.Column('base_amount', sa.Numeric(precision=18, scale=2), nullable=False),
    sa.Column('tax_amount', sa.Numeric(precision=18, scale=2), nullable=False),
    sa.Column('rule_code', sa.String(length=100), nullable=False),
    sa.Column('return_box', sa.String(length=40), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_document_tax_lines_document', 'document_tax_lines', ['document_type', 'document_id'], unique=False)
    op.create_table('invoice_series',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('fin_registration_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('scope_key', sa.String(length=36), nullable=False),
    sa.Column('doc_type', sa.String(length=50), nullable=False),
    sa.Column('prefix', sa.String(length=20), nullable=False),
    sa.Column('fiscal_year', sa.String(length=10), nullable=False),
    sa.Column('format', sa.String(length=100), nullable=True),
    sa.Column('next_number', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('organization_id', 'scope_key', 'doc_type', 'fiscal_year', name='uq_invoice_series_scope')
    )
    op.create_index(op.f('ix_invoice_series_fin_registration_id'), 'invoice_series', ['fin_registration_id'], unique=False)
    op.create_index(op.f('ix_invoice_series_organization_id'), 'invoice_series', ['organization_id'], unique=False)
    op.create_table('org_tax_registrations',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('regime_code', sa.String(length=40), nullable=False),
    sa.Column('registration_no', sa.String(length=50), nullable=False),
    sa.Column('legal_name', sa.String(length=512), nullable=False),
    sa.Column('trade_name', sa.String(length=512), nullable=True),
    sa.Column('jurisdiction_code', sa.String(length=20), nullable=True),
    sa.Column('registration_type', sa.String(length=40), nullable=False),
    sa.Column('address', sa.JSON(), nullable=True),
    sa.Column('lut_number', sa.String(length=100), nullable=True),
    sa.Column('lut_valid_from', sa.Date(), nullable=True),
    sa.Column('lut_valid_to', sa.Date(), nullable=True),
    sa.Column('is_default', sa.Boolean(), nullable=False),
    sa.Column('valid_from', sa.Date(), nullable=True),
    sa.Column('valid_to', sa.Date(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('organization_id', 'regime_code', 'registration_no', name='uq_org_tax_registrations_number')
    )
    op.create_index(op.f('ix_org_tax_registrations_organization_id'), 'org_tax_registrations', ['organization_id'], unique=False)
    op.create_table('payments',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('client_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('receipt_no', sa.String(length=100), nullable=False),
    sa.Column('amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('currency', sa.String(length=10), nullable=False),
    sa.Column('method', sa.String(length=50), nullable=False),
    sa.Column('gateway', sa.String(length=50), nullable=True),
    sa.Column('gateway_payment_id', sa.String(length=255), nullable=True),
    sa.Column('bank_reference', sa.String(length=255), nullable=True),
    sa.Column('charges', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('tds_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('unapplied_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('received_in_account_id', database.types.UUIDType(), nullable=True),
    sa.Column('status', sa.String(length=50), nullable=False),
    sa.Column('recorded_by', database.types.UUIDType(length=36), nullable=False),
    sa.Column('received_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('organization_id', 'receipt_no', name='uq_payments_org_receipt_no')
    )
    op.create_index(op.f('ix_payments_client_id'), 'payments', ['client_id'], unique=False)
    op.create_index(op.f('ix_payments_gateway_payment_id'), 'payments', ['gateway_payment_id'], unique=False)
    op.create_index(op.f('ix_payments_organization_id'), 'payments', ['organization_id'], unique=False)
    op.create_index(op.f('ix_payments_receipt_no'), 'payments', ['receipt_no'], unique=False)
    op.create_index(op.f('ix_payments_status'), 'payments', ['status'], unique=False)
    op.create_table('tax_config_entries',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('kind', sa.String(length=40), nullable=False),
    sa.Column('code', sa.String(length=100), nullable=False),
    sa.Column('effective_from', sa.Date(), nullable=False),
    sa.Column('effective_to', sa.Date(), nullable=True),
    sa.Column('data', sa.JSON(), nullable=False),
    sa.Column('origin', sa.String(length=60), nullable=False),
    sa.Column('locally_modified', sa.Boolean(), nullable=False),
    sa.Column('created_by', database.types.UUIDType(length=36), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('organization_id', 'kind', 'code', 'effective_from', name='uq_tax_config_entries_key')
    )
    op.create_index('ix_tax_config_entries_org_kind', 'tax_config_entries', ['organization_id', 'kind'], unique=False)
    op.create_table('tax_config_revisions',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('source', sa.String(length=60), nullable=False),
    sa.Column('summary', sa.Text(), nullable=False),
    sa.Column('changed_by', database.types.UUIDType(length=36), nullable=True),
    sa.Column('changed_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('organization_id', 'revision', name='uq_tax_config_revisions_org_revision')
    )
    op.create_index(op.f('ix_tax_config_revisions_organization_id'), 'tax_config_revisions', ['organization_id'], unique=False)
    op.create_table('tax_pack_applications',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('pack_code', sa.String(length=60), nullable=False),
    sa.Column('pack_version', sa.Integer(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('summary', sa.JSON(), nullable=False),
    sa.Column('applied_by', database.types.UUIDType(length=36), nullable=True),
    sa.Column('applied_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_tax_pack_applications_organization_id'), 'tax_pack_applications', ['organization_id'], unique=False)
    op.create_table('webhook_inbox',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('provider', sa.String(length=100), nullable=False),
    sa.Column('provider_event_id', sa.String(length=255), nullable=False),
    sa.Column('payload', sa.JSON(), nullable=True),
    sa.Column('received_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('processed_at', sa.DateTime(), nullable=True),
    sa.Column('status', sa.String(length=50), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_webhook_inbox_provider'), 'webhook_inbox', ['provider'], unique=False)
    op.create_index(op.f('ix_webhook_inbox_provider_event_id'), 'webhook_inbox', ['provider_event_id'], unique=True)
    op.create_index(op.f('ix_webhook_inbox_status'), 'webhook_inbox', ['status'], unique=False)
    op.create_table('client_tax_profiles',
    sa.Column('client_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('registration_type', sa.String(length=40), nullable=True),
    sa.Column('registration_no', sa.String(length=50), nullable=True),
    sa.Column('place_of_supply', sa.String(length=20), nullable=True),
    sa.Column('country', sa.String(length=2), nullable=True),
    sa.Column('tds_section_code', sa.String(length=100), nullable=True),
    sa.Column('lower_deduction_certificates', sa.JSON(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('updated_by', database.types.UUIDType(length=36), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['client_id'], ['customers.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('client_id')
    )
    op.create_index(op.f('ix_client_tax_profiles_organization_id'), 'client_tax_profiles', ['organization_id'], unique=False)
    op.create_table('collection_followups',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('case_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('channel', sa.String(length=50), nullable=False),
    sa.Column('by_user_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('outcome', sa.String(length=255), nullable=True),
    sa.Column('followed_up_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.ForeignKeyConstraint(['case_id'], ['collection_cases.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_collection_followups_case_id'), 'collection_followups', ['case_id'], unique=False)
    op.create_table('invoices',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('series_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('original_invoice_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('invoice_no', sa.String(length=100), nullable=True),
    sa.Column('doc_type', sa.String(length=50), nullable=False),
    sa.Column('context_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('contract_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('work_unit_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('service_period_start', sa.Date(), nullable=True),
    sa.Column('service_period_end', sa.Date(), nullable=True),
    sa.Column('client_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('issue_date', sa.Date(), nullable=True),
    sa.Column('due_date', sa.Date(), nullable=True),
    sa.Column('supplier_gstin', sa.String(length=20), nullable=False),
    sa.Column('recipient_gstin', sa.String(length=20), nullable=True),
    sa.Column('place_of_supply', sa.String(length=100), nullable=False),
    sa.Column('reverse_charge', sa.Boolean(), nullable=False),
    sa.Column('currency', sa.String(length=10), nullable=False),
    sa.Column('exchange_rate', sa.Numeric(precision=12, scale=6), nullable=False),
    sa.Column('taxable_total', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('igst_total', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('cgst_total', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('sgst_total', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('grand_total', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('amount_settled', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('balance_due', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('status', sa.String(length=50), nullable=False),
    sa.Column('irn', sa.String(length=100), nullable=True),
    sa.Column('ack_no', sa.String(length=50), nullable=True),
    sa.Column('signed_at', sa.DateTime(), nullable=True),
    sa.Column('pdf_document_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('issued_by', database.types.UUIDType(length=36), nullable=True),
    sa.Column('client_snapshot', sa.JSON(), nullable=True),
    sa.Column('tax_registration_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('supplier_snapshot', sa.JSON(), nullable=True),
    sa.Column('supply_type', sa.String(length=20), nullable=True),
    sa.Column('tax_point_date', sa.Date(), nullable=True),
    sa.Column('round_off', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('config_revision', sa.Integer(), nullable=True),
    sa.Column('tax_notes', sa.JSON(), nullable=True),
    sa.Column('withholding', sa.JSON(), nullable=True),
    sa.Column('expected_withholding', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('credited_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('written_off_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('schedule_line_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('note_reason', sa.String(length=40), nullable=True),
    sa.Column('note_text', sa.Text(), nullable=True),
    sa.Column('deadline_override_reason', sa.Text(), nullable=True),
    sa.Column('sent_at', sa.DateTime(), nullable=True),
    sa.Column('converted_to_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('converted_from_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('customer_po_number', sa.String(length=100), nullable=True),
    sa.Column('customer_po_date', sa.Date(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['original_invoice_id'], ['invoices.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['series_id'], ['invoice_series.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('irn'),
    sa.UniqueConstraint('organization_id', 'supplier_gstin', 'invoice_no', name='uq_invoices_org_gstin_invoice_no'),
    sa.UniqueConstraint('schedule_line_id', name='uq_invoices_schedule_line_id')
    )
    op.create_index(op.f('ix_invoices_client_id'), 'invoices', ['client_id'], unique=False)
    op.create_index(op.f('ix_invoices_context_id'), 'invoices', ['context_id'], unique=False)
    op.create_index(op.f('ix_invoices_contract_id'), 'invoices', ['contract_id'], unique=False)
    op.create_index(op.f('ix_invoices_converted_from_id'), 'invoices', ['converted_from_id'], unique=False)
    op.create_index(op.f('ix_invoices_doc_type'), 'invoices', ['doc_type'], unique=False)
    op.create_index(op.f('ix_invoices_invoice_no'), 'invoices', ['invoice_no'], unique=False)
    op.create_index(op.f('ix_invoices_organization_id'), 'invoices', ['organization_id'], unique=False)
    op.create_index(op.f('ix_invoices_status'), 'invoices', ['status'], unique=False)
    op.create_index(op.f('ix_invoices_tax_registration_id'), 'invoices', ['tax_registration_id'], unique=False)
    op.create_table('refunds',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('payment_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('gateway_refund_id', sa.String(length=255), nullable=True),
    sa.Column('status', sa.String(length=50), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.ForeignKeyConstraint(['payment_id'], ['payments.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_refunds_gateway_refund_id'), 'refunds', ['gateway_refund_id'], unique=False)
    op.create_index(op.f('ix_refunds_payment_id'), 'refunds', ['payment_id'], unique=False)
    op.create_index(op.f('ix_refunds_status'), 'refunds', ['status'], unique=False)
    op.create_table('collection_case_invoices',
    sa.Column('case_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('invoice_id', database.types.UUIDType(length=36), nullable=False),
    sa.ForeignKeyConstraint(['case_id'], ['collection_cases.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('case_id', 'invoice_id')
    )
    op.create_table('invoice_lines',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('invoice_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('schedule_line_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('offering_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('line_no', sa.Integer(), nullable=False),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('hsn_code', sa.String(length=20), nullable=True),
    sa.Column('quantity', sa.Numeric(precision=15, scale=4), nullable=False),
    sa.Column('unit_price', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('discount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('taxable_value', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('igst_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('cgst_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('sgst_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('line_total', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('tax_category_code', sa.String(length=100), nullable=True),
    sa.Column('tax_rate', sa.Numeric(precision=9, scale=4), nullable=True),
    sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_invoice_lines_invoice_id'), 'invoice_lines', ['invoice_id'], unique=False)
    op.create_table('invoice_write_offs',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('invoice_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('amount', sa.Numeric(precision=18, scale=2), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('written_off_on', sa.Date(), nullable=False),
    sa.Column('created_by', database.types.UUIDType(length=36), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_invoice_write_offs_invoice_id'), 'invoice_write_offs', ['invoice_id'], unique=False)
    op.create_index(op.f('ix_invoice_write_offs_organization_id'), 'invoice_write_offs', ['organization_id'], unique=False)
    op.create_table('payment_allocations',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('payment_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('invoice_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('tds_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('tds_section_code', sa.String(length=100), nullable=True),
    sa.Column('gst_tds_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('allocated_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['payment_id'], ['payments.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_payment_allocations_invoice_id'), 'payment_allocations', ['invoice_id'], unique=False)
    op.create_index(op.f('ix_payment_allocations_payment_id'), 'payment_allocations', ['payment_id'], unique=False)
    op.create_table('tds_receivables',
    sa.Column('id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('client_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('payment_id', database.types.UUIDType(length=36), nullable=False),
    sa.Column('allocation_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('invoice_id', database.types.UUIDType(length=36), nullable=True),
    sa.Column('section_code', sa.String(length=100), nullable=True),
    sa.Column('statute_ref', sa.String(length=200), nullable=True),
    sa.Column('amount', sa.Numeric(precision=18, scale=2), nullable=False),
    sa.Column('deducted_on', sa.Date(), nullable=False),
    sa.Column('fiscal_year', sa.String(length=10), nullable=False),
    sa.Column('quarter', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=30), nullable=False),
    sa.Column('certificate_no', sa.String(length=100), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['allocation_id'], ['payment_allocations.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['payment_id'], ['payments.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_tds_receivables_client_id'), 'tds_receivables', ['client_id'], unique=False)
    op.create_index(op.f('ix_tds_receivables_invoice_id'), 'tds_receivables', ['invoice_id'], unique=False)
    op.create_index(op.f('ix_tds_receivables_organization_id'), 'tds_receivables', ['organization_id'], unique=False)
    op.create_index(op.f('ix_tds_receivables_payment_id'), 'tds_receivables', ['payment_id'], unique=False)
    op.create_index(op.f('ix_tds_receivables_status'), 'tds_receivables', ['status'], unique=False)
    op.add_column('finance_settings', sa.Column('invoice_requires_schedule', sa.Boolean(), server_default=sa.text('1'), nullable=False))
    op.add_column('finance_settings', sa.Column('credit_note_deadline_mode', sa.String(length=20), server_default='block', nullable=False))
    op.add_column('finance_settings', sa.Column('collections_on_net', sa.Boolean(), server_default=sa.text('1'), nullable=False))
    op.add_column('finance_settings', sa.Column('default_payment_terms_days', sa.Integer(), server_default='15', nullable=False))
    op.add_column('finance_settings', sa.Column('default_tax_category', sa.String(length=100), nullable=True))
    op.add_column('finance_settings', sa.Column('deductee_type', sa.String(length=40), nullable=True))
    op.add_column('finance_settings', sa.Column('version', sa.Integer(), server_default='1', nullable=False))


def downgrade() -> None:
    op.drop_column('finance_settings', 'version')
    op.drop_column('finance_settings', 'deductee_type')
    op.drop_column('finance_settings', 'default_tax_category')
    op.drop_column('finance_settings', 'default_payment_terms_days')
    op.drop_column('finance_settings', 'collections_on_net')
    op.drop_column('finance_settings', 'credit_note_deadline_mode')
    op.drop_column('finance_settings', 'invoice_requires_schedule')
    op.drop_index(op.f('ix_tds_receivables_status'), table_name='tds_receivables')
    op.drop_index(op.f('ix_tds_receivables_payment_id'), table_name='tds_receivables')
    op.drop_index(op.f('ix_tds_receivables_organization_id'), table_name='tds_receivables')
    op.drop_index(op.f('ix_tds_receivables_invoice_id'), table_name='tds_receivables')
    op.drop_index(op.f('ix_tds_receivables_client_id'), table_name='tds_receivables')
    op.drop_table('tds_receivables')
    op.drop_index(op.f('ix_payment_allocations_payment_id'), table_name='payment_allocations')
    op.drop_index(op.f('ix_payment_allocations_invoice_id'), table_name='payment_allocations')
    op.drop_table('payment_allocations')
    op.drop_index(op.f('ix_invoice_write_offs_organization_id'), table_name='invoice_write_offs')
    op.drop_index(op.f('ix_invoice_write_offs_invoice_id'), table_name='invoice_write_offs')
    op.drop_table('invoice_write_offs')
    op.drop_index(op.f('ix_invoice_lines_invoice_id'), table_name='invoice_lines')
    op.drop_table('invoice_lines')
    op.drop_table('collection_case_invoices')
    op.drop_index(op.f('ix_refunds_status'), table_name='refunds')
    op.drop_index(op.f('ix_refunds_payment_id'), table_name='refunds')
    op.drop_index(op.f('ix_refunds_gateway_refund_id'), table_name='refunds')
    op.drop_table('refunds')
    op.drop_index(op.f('ix_invoices_tax_registration_id'), table_name='invoices')
    op.drop_index(op.f('ix_invoices_status'), table_name='invoices')
    op.drop_index(op.f('ix_invoices_organization_id'), table_name='invoices')
    op.drop_index(op.f('ix_invoices_invoice_no'), table_name='invoices')
    op.drop_index(op.f('ix_invoices_doc_type'), table_name='invoices')
    op.drop_index(op.f('ix_invoices_converted_from_id'), table_name='invoices')
    op.drop_index(op.f('ix_invoices_contract_id'), table_name='invoices')
    op.drop_index(op.f('ix_invoices_context_id'), table_name='invoices')
    op.drop_index(op.f('ix_invoices_client_id'), table_name='invoices')
    op.drop_table('invoices')
    op.drop_index(op.f('ix_collection_followups_case_id'), table_name='collection_followups')
    op.drop_table('collection_followups')
    op.drop_index(op.f('ix_client_tax_profiles_organization_id'), table_name='client_tax_profiles')
    op.drop_table('client_tax_profiles')
    op.drop_index(op.f('ix_webhook_inbox_status'), table_name='webhook_inbox')
    op.drop_index(op.f('ix_webhook_inbox_provider_event_id'), table_name='webhook_inbox')
    op.drop_index(op.f('ix_webhook_inbox_provider'), table_name='webhook_inbox')
    op.drop_table('webhook_inbox')
    op.drop_index(op.f('ix_tax_pack_applications_organization_id'), table_name='tax_pack_applications')
    op.drop_table('tax_pack_applications')
    op.drop_index(op.f('ix_tax_config_revisions_organization_id'), table_name='tax_config_revisions')
    op.drop_table('tax_config_revisions')
    op.drop_index('ix_tax_config_entries_org_kind', table_name='tax_config_entries')
    op.drop_table('tax_config_entries')
    op.drop_index(op.f('ix_payments_status'), table_name='payments')
    op.drop_index(op.f('ix_payments_receipt_no'), table_name='payments')
    op.drop_index(op.f('ix_payments_organization_id'), table_name='payments')
    op.drop_index(op.f('ix_payments_gateway_payment_id'), table_name='payments')
    op.drop_index(op.f('ix_payments_client_id'), table_name='payments')
    op.drop_table('payments')
    op.drop_index(op.f('ix_org_tax_registrations_organization_id'), table_name='org_tax_registrations')
    op.drop_table('org_tax_registrations')
    op.drop_index(op.f('ix_invoice_series_organization_id'), table_name='invoice_series')
    op.drop_index(op.f('ix_invoice_series_fin_registration_id'), table_name='invoice_series')
    op.drop_table('invoice_series')
    op.drop_index('ix_document_tax_lines_document', table_name='document_tax_lines')
    op.drop_table('document_tax_lines')
    op.drop_index(op.f('ix_customers_organization_id'), table_name='customers')
    op.drop_index(op.f('ix_customers_code'), table_name='customers')
    op.drop_table('customers')
    op.drop_index(op.f('ix_collection_cases_status'), table_name='collection_cases')
    op.drop_index(op.f('ix_collection_cases_owner_user_id'), table_name='collection_cases')
    op.drop_index(op.f('ix_collection_cases_organization_id'), table_name='collection_cases')
    op.drop_index(op.f('ix_collection_cases_client_id'), table_name='collection_cases')
    op.drop_table('collection_cases')
    op.drop_index(op.f('ix_accounting_exports_status'), table_name='accounting_exports')
    op.drop_index(op.f('ix_accounting_exports_organization_id'), table_name='accounting_exports')
    op.drop_index(op.f('ix_accounting_exports_entity_id'), table_name='accounting_exports')
    op.drop_table('accounting_exports')
