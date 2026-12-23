"""Tests for recurring bills, runner drafts, and subscription_id journal dimensions (step 5.7)."""
import asyncio
from datetime import date
from decimal import Decimal
import json
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
import models  # noqa: F401
from models.bill import Bill, BillLine
from models.customer import Customer
from models.invoice import Invoice, InvoiceLine
from models.ledger import JournalEntry, JournalLine
from models.recurring import RecurringBill, RecurringBillLine, RecurringBillRun, Subscription
from models.tax_registration import OrgTaxRegistration
from models.vendor import Vendor
from services import chart_of_accounts as chart, payables_postings, sales_postings
from services.recurring_bills import run_one_recurring_bill
from tests.conftest import ADDRESS, BASE, TEST_ORG_ID, TEST_SUPPLIER_GSTIN, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def _seed_refs(factory):
    cid, vid, sid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with factory() as session:
        session.add(OrgTaxRegistration(
            organization_id=TEST_ORG_ID, regime_code="IN-GST", registration_no=TEST_SUPPLIER_GSTIN,
            legal_name="Fillip Test Pvt Ltd", jurisdiction_code="29", is_default=True,
        ))
        session.add(Customer(
            id=cid, organization_id=TEST_ORG_ID, code=f"C-{cid.hex[:6]}", name="Acme",
            country="IN", state_code="29", status="active", billing_address=json.dumps(ADDRESS),
        ))
        session.add(Vendor(
            id=vid, organization_id=TEST_ORG_ID, code=f"V-{vid.hex[:6]}", name="AWS India",
            vendor_type="cloud", state_code="29", status="active",
        ))
        session.add(Subscription(
            id=sid, organization_id=TEST_ORG_ID, customer_id=cid, source="manual",
            billing="invoice", name="Managed Cloud", period="month", status="active",
        ))
        acct = await chart.system_account(session, TEST_ORG_ID, "expense_other")
        await session.commit()
    return cid, vid, sid, acct.id


async def test_recurring_bill_crud_run_now_and_lifecycle(client_as, test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    _cid, vid, sid, acct_id = await _seed_refs(factory)
    client = client_as("finance.bill.read", "finance.bill.write", "finance.subscription.read")

    # Missing account/category is refused upfront.
    bad = await client.post(f"{BASE}/recurring-bills", json={
        "vendor_id": str(vid), "name": "Bad", "currency": "INR", "period": "month",
        "start_date": "2026-04-01", "lines": [{"description": "No acct", "unit_price": "100.00"}],
    })
    assert bad.status_code == 422

    created = await client.post(f"{BASE}/recurring-bills", json={
        "vendor_id": str(vid),
        "name": "AWS Hosting",
        "currency": "INR",
        "period": "month",
        "start_date": "2026-04-01",
        "due_days": 15,
        "lines": [{
            "description": "EC2 node",
            "ledger_account_id": str(acct_id),
            "quantity": "1.000",
            "unit_price": "2000.00",
            "subscription_id": str(sid),
        }],
    })
    assert created.status_code == 201, created.text
    rb = created.json()
    assert rb["period_amount"] == "2000.00"
    assert rb["lines"][0]["subscription_name"] == "Managed Cloud"

    # Manual run creates a draft bill with vendor_invoice_no empty and subscription_id copied.
    run = await client.post(f"{BASE}/recurring-bills/{rb['id']}/run", json={})
    assert run.status_code == 201, run.text
    bill_id = uuid.UUID(run.json()["bill_id"])

    # Running same period again returns 409.
    dup = await client.post(f"{BASE}/recurring-bills/{rb['id']}/run", json={"period_start": "2026-04-01"})
    assert dup.status_code == 409

    async with factory() as session:
        bill = await session.get(Bill, bill_id)
        assert bill.status == "draft"
        assert bill.vendor_invoice_no is None
        assert bill.bill_date == date(2026, 4, 1)
        assert bill.due_date == date(2026, 4, 16)
        bl = (await session.execute(select(BillLine).where(BillLine.bill_id == bill_id))).scalar_one()
        assert bl.subscription_id == sid

    # Subscription detail links this recurring bill line.
    sub_detail = await client.get(f"{BASE}/subscriptions/{sid}")
    assert sub_detail.status_code == 200
    assert len(sub_detail.json()["linked_recurring_bill_lines"]) == 1

    # Pause, resume, end.
    assert (await client.post(f"{BASE}/recurring-bills/{rb['id']}/pause")).json()["status"] == "paused"
    assert (await client.post(f"{BASE}/recurring-bills/{rb['id']}/resume")).json()["status"] == "active"
    assert (await client.post(f"{BASE}/recurring-bills/{rb['id']}/end", json={})).json()["status"] == "ended"


async def test_concurrent_recurring_bill_runner_claims_once(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rb.db'}", echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        _cid, vid, sid, acct_id = await _seed_refs(factory)
        rb_id = uuid.uuid4()
        async with factory() as session:
            session.add(RecurringBill(
                id=rb_id, organization_id=TEST_ORG_ID, vendor_id=vid, name="Monthly SaaS",
                currency="INR", period="month", start_date=date(2026, 4, 1),
                next_bill_date=date(2026, 4, 1), due_days=10, status="active", version=1,
            ))
            session.add(RecurringBillLine(
                recurring_bill_id=rb_id, line_no=1, ledger_account_id=acct_id, description="Seat fee",
                quantity=Decimal("1.000"), unit_price=Decimal("1000.00"), subscription_id=sid,
            ))
            await session.commit()

        r1, r2 = await asyncio.gather(
            run_one_recurring_bill(factory, rb_id, date(2026, 4, 1)),
            run_one_recurring_bill(factory, rb_id, date(2026, 4, 1)),
        )
        assert sorted([r1, r2]) == ["created", "skipped"]
        async with factory() as session:
            bills = (await session.execute(select(Bill))).scalars().all()
            assert len(bills) == 1
            assert bills[0].status == "draft"
    finally:
        await engine.dispose()


async def test_recurring_bill_run_that_loses_the_claim_is_skipped(test_engine, monkeypatch):
    """The claim is taken between this run's check and its insert, so the insert is what fails."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    _cid, vid, _sid, _acct_id = await _seed_refs(factory)
    rb_id = uuid.uuid4()
    async with factory() as session:
        session.add(RecurringBill(
            id=rb_id, organization_id=TEST_ORG_ID, vendor_id=vid, name="Monthly SaaS",
            currency="INR", period="month", start_date=date(2026, 4, 1),
            next_bill_date=date(2026, 4, 1), due_days=10, status="active", version=1,
        ))
        session.add(RecurringBillRun(
            recurring_bill_id=rb_id, period_start=date(2026, 4, 1), period_end=date(2026, 4, 30), status="created",
        ))
        await session.commit()

    real_scalar = AsyncSession.scalar
    seen: list[bool] = []

    async def blind_once(self, statement, *args, **kwargs):
        if not seen:
            seen.append(True)
            return None
        return await real_scalar(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", blind_once)
    assert await run_one_recurring_bill(factory, rb_id, date(2026, 4, 1)) == "skipped"


async def test_subscription_id_reaches_posted_bill_and_invoice_journal_lines(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    cid, vid, sid, _acct_id = await _seed_refs(factory)

    async with factory() as session:
        bill = Bill(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, vendor_id=vid, bill_no="BILL-SUB-1",
            bill_date=date(2026, 4, 1), due_date=date(2026, 4, 15), currency="INR",
            taxable_total=Decimal("1000.00"), grand_total=Decimal("1000.00"),
            net_payable=Decimal("1000.00"), balance_due=Decimal("1000.00"),
            status="open", created_by=TEST_USER_ID,
        )
        session.add(bill)
        await session.flush()
        session.add(BillLine(
            bill_id=bill.id, line_no=1, line_kind="expense", description="Hosting cost",
            quantity=Decimal("1.000"), unit_price=Decimal("1000.00"),
            taxable_amount=Decimal("1000.00"), line_total=Decimal("1000.00"),
            itc_claimable=True, subscription_id=sid,
        ))
        await session.flush()
        await payables_postings.sync_bill(session, bill, created_by=TEST_USER_ID)

        inv = Invoice(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, client_id=cid, invoice_no="INV-SUB-1",
            doc_type="tax_invoice", status="issued", issue_date=date(2026, 4, 1),
            supplier_gstin=TEST_SUPPLIER_GSTIN, place_of_supply="29", currency="INR",
            taxable_total=Decimal("2500.00"), grand_total=Decimal("2500.00"),
            balance_due=Decimal("2500.00"),
        )
        session.add(inv)
        await session.flush()
        session.add(InvoiceLine(
            invoice_id=inv.id, line_no=1, description="Cloud fee",
            quantity=Decimal("1.0000"), unit_price=Decimal("2500.00"),
            taxable_value=Decimal("2500.00"), line_total=Decimal("2500.00"),
            subscription_id=sid,
        ))
        await session.flush()
        await sales_postings.sync_invoice(session, inv, created_by=TEST_USER_ID)
        await session.commit()

        jlines = (await session.execute(select(JournalLine))).scalars().all()
        sub_lines = [jl for jl in jlines if jl.subscription_id == sid]
        assert len(sub_lines) == 2
        assert sum(jl.debit for jl in jlines) == sum(jl.credit for jl in jlines)
