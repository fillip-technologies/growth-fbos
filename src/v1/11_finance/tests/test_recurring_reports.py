"""Tests for MRR, margin (ledger + credit note + reversal + permission gate), and renewals reports (step 5.8)."""
from datetime import date, timedelta
from decimal import Decimal
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.bill import Bill, BillLine
from models.customer import Customer
from models.invoice import Invoice, InvoiceLine
from models.ledger import JournalEntry
from models.recurring import RecurringBill, Subscription, SubscriptionItem
from models.vendor import Vendor
from services import payables_postings, sales_postings
from tests.conftest import BASE, TEST_ORG_ID, TEST_SUPPLIER_GSTIN, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def _seed_customer(session, name="Acme") -> uuid.UUID:
    cid = uuid.uuid4()
    session.add(Customer(id=cid, organization_id=TEST_ORG_ID, code=f"C-{cid.hex[:6]}", name=name, country="IN", status="active"))
    await session.flush()
    return cid


async def _seed_vendor(session, name="AWS") -> uuid.UUID:
    vid = uuid.uuid4()
    session.add(Vendor(id=vid, organization_id=TEST_ORG_ID, code=f"V-{vid.hex[:6]}", name=name, status="active"))
    await session.flush()
    return vid


async def test_mrr_movement_and_currency_separation(client_as, test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        cid = await _seed_customer(session)
        # Active INR yearly (12000/yr = 1000/mo), starts April 2026
        s1 = uuid.uuid4()
        session.add(Subscription(
            id=s1, organization_id=TEST_ORG_ID, customer_id=cid, source="manual", billing="invoice",
            name="Annual Hosting", currency="INR", period="year", start_date=date(2026, 4, 1), status="active",
        ))
        session.add(SubscriptionItem(subscription_id=s1, line_no=1, description="Hosting", quantity=Decimal("1"), unit_price=Decimal("12000.00")))

        # Churned INR monthly (500/mo), ran March–May 2026
        s2 = uuid.uuid4()
        session.add(Subscription(
            id=s2, organization_id=TEST_ORG_ID, customer_id=cid, source="manual", billing="invoice",
            name="Old Plan", currency="INR", period="month", start_date=date(2026, 3, 1), end_date=date(2026, 5, 15), status="cancelled",
        ))
        session.add(SubscriptionItem(subscription_id=s2, line_no=1, description="Old", quantity=Decimal("1"), unit_price=Decimal("500.00")))

        # USD subscription must NOT mix into INR MRR
        s_usd = uuid.uuid4()
        session.add(Subscription(
            id=s_usd, organization_id=TEST_ORG_ID, customer_id=cid, source="manual", billing="invoice",
            name="USD SaaS", currency="USD", period="month", start_date=date(2026, 4, 1), status="active",
        ))
        session.add(SubscriptionItem(subscription_id=s_usd, line_no=1, description="SaaS", quantity=Decimal("1"), unit_price=Decimal("100.00")))

        # spend_rebill contract term excluded from MRR
        s_rebill = uuid.uuid4()
        session.add(Subscription(
            id=s_rebill, organization_id=TEST_ORG_ID, customer_id=cid, source="contract_term", billing="contract",
            name="Ad spend rebill", currency="INR", period="month", start_date=date(2026, 1, 1), status="active",
            attributes={"fee_type": "spend_rebill"},
        ))
        await session.commit()

    reader = client_as("finance.subscription.read")
    res = await reader.get(f"{BASE}/subscriptions/mrr", params={"from": "2026-04-01", "to": "2026-06-30"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["currency"] == "INR"
    assert data["mrr"] == "1000.00"
    assert data["arr"] == "12000.00"
    assert data["active_count"] == 1
    assert data["other_currencies"] == [{"currency": "USD", "mrr": "100.00", "arr": "1200.00", "active_count": 1}]

    by_month = {m["month"]: m for m in data["months"]}
    assert by_month["2026-04"]["new"] == "1000.00"
    assert by_month["2026-04"]["mrr"] == "1500.00"
    assert by_month["2026-05"]["churn"] == "500.00"
    assert by_month["2026-05"]["mrr"] == "1000.00"


async def test_margin_from_posted_lines_credit_note_reversal_and_permission_gate(client_as, test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        cid = await _seed_customer(session, "Beta Co")
        vid = await _seed_vendor(session)
        sid = uuid.uuid4()
        oid = uuid.uuid4()
        session.add(Subscription(
            id=sid, organization_id=TEST_ORG_ID, customer_id=cid, source="manual", billing="invoice",
            name="Cloud Sub", currency="INR", period="month", status="active",
            cost_amount=Decimal("200.00"), cost_period="month",
        ))
        session.add(SubscriptionItem(
            subscription_id=sid, line_no=1, offering_id=oid, description="Cloud",
            quantity=Decimal("1"), unit_price=Decimal("3000.00"),
        ))
        await session.flush()

        # Issued invoice: 3000 income
        inv = Invoice(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, client_id=cid, invoice_no="INV-M1",
            doc_type="tax_invoice", status="issued", issue_date=date(2026, 4, 5),
            supplier_gstin=TEST_SUPPLIER_GSTIN, place_of_supply="29", currency="INR",
            taxable_total=Decimal("3000.00"), grand_total=Decimal("3000.00"), balance_due=Decimal("3000.00"),
        )
        session.add(inv)
        await session.flush()
        session.add(InvoiceLine(
            invoice_id=inv.id, line_no=1, offering_id=oid, subscription_id=sid, description="Cloud",
            quantity=Decimal("1"), unit_price=Decimal("3000.00"), taxable_value=Decimal("3000.00"), line_total=Decimal("3000.00"),
        ))
        await session.flush()
        await sales_postings.sync_invoice(session, inv, created_by=TEST_USER_ID)

        # Credit note: -500 income
        cn = Invoice(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, client_id=cid, invoice_no="CN-M1",
            doc_type="credit_note", status="issued", issue_date=date(2026, 4, 10),
            original_invoice_id=inv.id, supplier_gstin=TEST_SUPPLIER_GSTIN, place_of_supply="29", currency="INR",
            taxable_total=Decimal("500.00"), grand_total=Decimal("500.00"), balance_due=Decimal("0.00"),
        )
        session.add(cn)
        await session.flush()
        session.add(InvoiceLine(
            invoice_id=cn.id, line_no=1, offering_id=oid, subscription_id=sid, description="Rebate",
            quantity=Decimal("1"), unit_price=Decimal("500.00"), taxable_value=Decimal("500.00"), line_total=Decimal("500.00"),
        ))
        await session.flush()
        await sales_postings.sync_invoice(session, cn, created_by=TEST_USER_ID)

        # Cancelled/reversed invoice: must drop out!
        inv_cancel = Invoice(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, client_id=cid, invoice_no="INV-C1",
            doc_type="tax_invoice", status="issued", issue_date=date(2026, 4, 12),
            supplier_gstin=TEST_SUPPLIER_GSTIN, place_of_supply="29", currency="INR",
            taxable_total=Decimal("999.00"), grand_total=Decimal("999.00"), balance_due=Decimal("999.00"),
        )
        session.add(inv_cancel)
        await session.flush()
        session.add(InvoiceLine(
            invoice_id=inv_cancel.id, line_no=1, offering_id=oid, subscription_id=sid, description="Cancelled",
            quantity=Decimal("1"), unit_price=Decimal("999.00"), taxable_value=Decimal("999.00"), line_total=Decimal("999.00"),
        ))
        await session.flush()
        await sales_postings.sync_invoice(session, inv_cancel, created_by=TEST_USER_ID)
        inv_cancel.status = "cancelled"
        await sales_postings.sync_invoice(session, inv_cancel, created_by=TEST_USER_ID)

        # Open bill: 800 expense
        bill = Bill(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, vendor_id=vid, bill_no="BILL-M1",
            bill_date=date(2026, 4, 8), due_date=date(2026, 4, 20), currency="INR",
            taxable_total=Decimal("800.00"), grand_total=Decimal("800.00"),
            net_payable=Decimal("800.00"), balance_due=Decimal("800.00"), status="open", created_by=TEST_USER_ID,
        )
        session.add(bill)
        await session.flush()
        session.add(BillLine(
            bill_id=bill.id, line_no=1, line_kind="expense", description="Infra",
            quantity=Decimal("1"), unit_price=Decimal("800.00"), taxable_amount=Decimal("800.00"),
            line_total=Decimal("800.00"), itc_claimable=True, subscription_id=sid,
        ))
        await session.flush()
        await payables_postings.sync_bill(session, bill, created_by=TEST_USER_ID)
        await session.commit()

    # Without finance.ledger.read: expected figures only.
    no_ledger = client_as("finance.subscription.read")
    res_no = await no_ledger.get(f"{BASE}/subscriptions/margin", params={"from": "2026-04-01", "to": "2026-04-30"})
    assert res_no.status_code == 200
    assert res_no.json()["has_ledger_access"] is False
    assert res_no.json()["rows"][0]["income"] is None
    assert res_no.json()["rows"][0]["expected_cost_monthly"] == "200.00"

    # With finance.ledger.read: net income 2500 (3000 - 500), expense 800, margin 1700.
    with_ledger = client_as("finance.subscription.read", "finance.ledger.read")
    res_ok = await with_ledger.get(f"{BASE}/subscriptions/margin", params={"from": "2026-04-01", "to": "2026-04-30", "group": "subscription"})
    assert res_ok.status_code == 200
    row = res_ok.json()["rows"][0]
    assert row["income"] == "2500.00"
    assert row["expense"] == "800.00"
    assert row["margin"] == "1700.00"

    # Also reflected on subscription detail.
    det = await with_ledger.get(f"{BASE}/subscriptions/{sid}")
    assert det.status_code == 200
    assert det.json()["margin_summary"]["ledger_margin"] == "1700.00"


async def test_renewals_report_merges_and_sorts(client_as, test_engine):
    today = date.today()
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        cid = await _seed_customer(session)
        vid = await _seed_vendor(session)
        session.add(Subscription(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, customer_id=cid, source="contract_term",
            billing="contract", contract_id=uuid.uuid4(), name="AMC End", period="year",
            status="active", end_date=today + timedelta(days=20),
        ))
        session.add(RecurringBill(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, vendor_id=vid, name="AWS Bill",
            currency="INR", period="month", start_date=today, next_bill_date=today + timedelta(days=10), status="active",
        ))
        await session.commit()

    reader = client_as("finance.subscription.read")
    res = await reader.get(f"{BASE}/subscriptions/renewals", params={"within": 30})
    assert res.status_code == 200
    items = res.json()["items"]
    assert [i["name"] for i in items] == ["AWS Bill", "AMC End"]
