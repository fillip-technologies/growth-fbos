"""Tests for customer statements of account (screen JSON and PDF) (Money phase 6, step 6.3)."""
from datetime import date, datetime
from decimal import Decimal
import uuid

import pytest

from models.customer import Customer
from models.invoice import Invoice
from models.payment import Payment, PaymentAllocation, Refund
from models.receivables import InvoiceWriteOff, TdsReceivable
import permissions
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def test_opening_balance_carries_forward_and_credits_lower_balance(admin, db_session):
    cust = Customer(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="C-STMT", name="Beta Corp", status="active",
    )
    db_session.add(cust)

    # February: invoice 10000, payment 4000 (cash 3500 + TDS 500), proforma/draft/cancelled ignored.
    inv_feb = Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="tax_invoice", invoice_no="INV-FEB",
        client_id=cust.id, issue_date=date(2026, 2, 5), due_date=date(2026, 2, 20),
        supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
        grand_total=10000, balance_due=6000, status="partially_paid",
    )
    inv_proforma = Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="proforma", invoice_no="PF-1",
        client_id=cust.id, issue_date=date(2026, 2, 10), due_date=date(2026, 2, 25),
        supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
        grand_total=99999, balance_due=0, status="sent",
    )
    inv_draft = Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="tax_invoice", invoice_no="DRF-1",
        client_id=cust.id, issue_date=date(2026, 2, 11), due_date=date(2026, 2, 25),
        supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
        grand_total=88888, balance_due=88888, status="draft",
    )
    inv_cancelled = Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="tax_invoice", invoice_no="CXL-1",
        client_id=cust.id, issue_date=date(2026, 2, 12), due_date=date(2026, 2, 25),
        supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
        grand_total=77777, balance_due=0, status="cancelled",
    )
    inv_usd = Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="tax_invoice", invoice_no="USD-1",
        client_id=cust.id, issue_date=date(2026, 2, 15), due_date=date(2026, 3, 15),
        supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="USD",
        grand_total=500, balance_due=500, status="issued",
    )
    pmt_feb = Payment(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, client_id=cust.id, receipt_no="RCP-1",
        amount=3500, currency="INR", method="bank_transfer", status="confirmed",
        recorded_by=TEST_USER_ID, received_at=datetime(2026, 2, 20, 10, 0, 0),
    )
    alloc_feb = PaymentAllocation(
        id=uuid.uuid4(), payment_id=pmt_feb.id, invoice_id=inv_feb.id,
        amount=3500, tds_amount=500, tds_section_code="194J",
        allocated_at=datetime(2026, 2, 20, 10, 0, 0),
    )
    tds_feb = TdsReceivable(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, client_id=cust.id,
        payment_id=pmt_feb.id, allocation_id=alloc_feb.id, invoice_id=inv_feb.id,
        section_code="194J", amount=Decimal("500.00"), deducted_on=date(2026, 2, 20),
        fiscal_year="2025-26", quarter=4, status="expected",
    )

    # March: debit note +2000, credit note -1000, write-off -500, refund +200 -> net +700.
    dn_mar = Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="debit_note", invoice_no="DN-MAR",
        original_invoice_id=inv_feb.id, client_id=cust.id, issue_date=date(2026, 3, 2), due_date=date(2026, 3, 20),
        supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
        grand_total=2000, balance_due=2000, status="issued",
    )
    cn_mar = Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="credit_note", invoice_no="CN-MAR",
        original_invoice_id=inv_feb.id, client_id=cust.id, issue_date=date(2026, 3, 5),
        supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
        grand_total=1000, balance_due=0, status="issued",
    )
    wo_mar = InvoiceWriteOff(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, invoice_id=inv_feb.id,
        amount=Decimal("500.00"), reason="Short pay", written_off_on=date(2026, 3, 10),
        created_by=TEST_USER_ID,
    )
    ref_mar = Refund(
        id=uuid.uuid4(), payment_id=pmt_feb.id, amount=200, reason="Bank bounce adjustment",
        status="processed", created_at=datetime(2026, 3, 12, 9, 0, 0),
    )

    db_session.add_all([
        inv_feb, inv_proforma, inv_draft, inv_cancelled, inv_usd,
        pmt_feb, alloc_feb, tds_feb, dn_mar, cn_mar, wo_mar, ref_mar,
    ])
    await db_session.commit()

    feb_res = await admin.get(f"{BASE}/customers/{cust.id}/statement?from=2026-02-01&to=2026-02-28&currency=INR")
    assert feb_res.status_code == 200, feb_res.text
    feb = feb_res.json()
    assert feb["currency"] == "INR"
    assert set(feb["available_currencies"]) == {"INR", "USD"}
    assert feb["opening_balance"] == "0.00"
    assert feb["closing_balance"] == "6000.00"
    assert [line["type"] for line in feb["lines"]] == ["invoice", "payment", "tds"]
    # Ageing as of Feb 28: INV-FEB due Feb 20 is 8 days overdue -> 1_30 bucket = 6000.
    aging_feb = {b["key"]: b["amount"] for b in feb["aging"]}
    assert aging_feb["1_30"] == "6000.00"

    mar_res = await admin.get(f"{BASE}/customers/{cust.id}/statement?from=2026-03-01&to=2026-03-31&currency=INR")
    assert mar_res.status_code == 200, mar_res.text
    mar = mar_res.json()
    assert mar["opening_balance"] == feb["closing_balance"] == "6000.00"
    assert mar["total_debits"] == "2200.00"
    assert mar["total_credits"] == "1500.00"
    assert mar["closing_balance"] == "6700.00"
    assert [line["type"] for line in mar["lines"]] == ["debit_note", "credit_note", "write_off", "refund"]
    # Check running balances step by step.
    assert [line["balance"] for line in mar["lines"]] == ["8000.00", "7000.00", "6500.00", "6700.00"]

    # USD statement is isolated and not converted.
    usd_res = await admin.get(f"{BASE}/customers/{cust.id}/statement?from=2026-02-01&to=2026-03-31&currency=USD")
    assert usd_res.status_code == 200, usd_res.text
    assert usd_res.json()["closing_balance"] == "500.00"
    assert len(usd_res.json()["lines"]) == 1

    # PDF returns application/pdf.
    pdf_res = await admin.get(f"{BASE}/customers/{cust.id}/statement.pdf?from=2026-03-01&to=2026-03-31&currency=INR")
    assert pdf_res.status_code == 200, pdf_res.text
    assert pdf_res.headers["content-type"] == "application/pdf"
    assert pdf_res.content.startswith(b"%PDF")


async def test_other_orgs_customer_is_404_and_permission_enforced(admin, client_as, db_session):
    other_cust = Customer(
        id=uuid.uuid4(), organization_id=OTHER_ORG_ID, code="C-OTHER", name="Other Corp", status="active",
    )
    db_session.add(other_cust)
    await db_session.commit()

    res = await admin.get(f"{BASE}/customers/{other_cust.id}/statement")
    assert res.status_code == 404

    no_inv = client_as(permissions.EXPENSE_READ)
    assert (await no_inv.get(f"{BASE}/customers/{other_cust.id}/statement")).status_code == 403
    assert (await no_inv.get(f"{BASE}/customers/{other_cust.id}/statement.pdf")).status_code == 403


async def test_statement_ageing_reconciles_with_advance_payment(admin, db_session):
    cust = Customer(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="C-ADV", name="Advance Corp", status="active",
    )
    db_session.add(cust)
    db_session.add(Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="tax_invoice", invoice_no="INV-ADV",
        client_id=cust.id, issue_date=date(2026, 4, 5), due_date=date(2026, 4, 30),
        supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
        grand_total=6000, balance_due=6000, status="issued",
    ))
    db_session.add(Payment(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, client_id=cust.id, receipt_no="RCP-ADV",
        amount=10000, currency="INR", method="bank_transfer", status="confirmed",
        recorded_by=TEST_USER_ID, received_at=datetime(2026, 4, 10, 12, 0, 0),
    ))
    await db_session.commit()

    res = await admin.get(f"{BASE}/customers/{cust.id}/statement?from=2026-04-01&to=2026-04-30&currency=INR")
    assert res.status_code == 200, res.text
    stmt = res.json()
    assert stmt["aging_total"] == "6000.00"
    assert stmt["unapplied_credits"] == "10000.00"
    assert stmt["closing_balance"] == "-4000.00"
    assert Decimal(stmt["aging_total"]) - Decimal(stmt["unapplied_credits"]) == Decimal(stmt["closing_balance"])

    # PDF also renders cleanly with the reconciliation rows.
    from services import customer_statements, pdf_render
    parsed = await customer_statements.build_statement(
        db_session, TEST_ORG_ID, cust.id, date(2026, 4, 1), date(2026, 4, 30), "INR"
    )
    html = pdf_render.statement_html(None, pdf_render.customer(cust), parsed)
    assert "Unapplied credits" in html
    assert "Open invoices (ageing total)" in html
