"""Tests for Money's subscription billing runner (Money plan step 5.4)."""
import asyncio
from datetime import date, timedelta
from decimal import Decimal
import json
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from database.base import Base
from models.customer import Customer
from models.finance import FinanceSettings
from models.invoice import Invoice, InvoiceLine
from models.recurring import Subscription, SubscriptionCharge, SubscriptionItem, SubscriptionPeriod
from models.tax_registration import OrgTaxRegistration
from services.recurring_runner import bill_one_subscription, run_subscription_billing
from tests.conftest import ADDRESS, TEST_ORG_ID, TEST_SUPPLIER_GSTIN

pytestmark = pytest.mark.asyncio


async def _setup_org(factory) -> uuid.UUID:
    cid = uuid.uuid4()
    async with factory() as session:
        session.add(OrgTaxRegistration(
            organization_id=TEST_ORG_ID, regime_code="IN-GST", registration_no=TEST_SUPPLIER_GSTIN,
            legal_name="Fillip Test Pvt Ltd", jurisdiction_code="29", is_default=True,
        ))
        session.add(Customer(
            id=cid, organization_id=TEST_ORG_ID, code=f"C-{cid.hex[:6]}", name="Acme",
            country="IN", state_code="29", status="active", billing_address=json.dumps(ADDRESS),
        ))
        await session.commit()
    return cid


async def _make_sub(factory, cid, **overrides) -> uuid.UUID:
    sid = uuid.uuid4()
    data = dict(
        id=sid, organization_id=TEST_ORG_ID, customer_id=cid, source="manual", billing="invoice",
        name="Hosting Plan", currency="INR", period="month", bill_timing="advance",
        prorate_first_period=True, start_date=date(2026, 4, 1), next_bill_date=date(2026, 4, 1),
        status="active", version=1,
    )
    data.update(overrides)
    items = data.pop("items", [("Monthly hosting", Decimal("1.000"), Decimal("3000.00"))])
    async with factory() as session:
        session.add(Subscription(**data))
        await session.flush()
        for idx, (desc, qty, price) in enumerate(items, start=1):
            session.add(SubscriptionItem(
                subscription_id=sid, line_no=idx, description=desc, quantity=qty, unit_price=price,
            ))
        await session.commit()
    return sid


async def test_concurrent_runs_bill_once_and_charges_billed_once(tmp_path, crm):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runner.db'}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    cid = await _setup_org(factory)
    sid = await _make_sub(factory, cid)

    async with factory() as session:
        session.add(SubscriptionCharge(
            id=uuid.uuid4(), subscription_id=sid, description="Extra 50GB",
            quantity=Decimal("1.000"), unit_price=Decimal("500.00"),
        ))
        await session.commit()

    # Run two concurrent attempts for the exact same period.
    # On SQLite file DB, the loser either skips on IntegrityError or waits; verify exact billing result.
    r1, r2 = await asyncio.gather(
        bill_one_subscription(factory, sid, date(2026, 4, 1)),
        bill_one_subscription(factory, sid, date(2026, 4, 1)),
    )
    assert sorted([r1, r2]) == ["invoiced", "skipped"]

    # Third attempt (sequential) must also skip.
    assert await bill_one_subscription(factory, sid, date(2026, 4, 1)) == "skipped"

    async with factory() as session:
        invoices = (await session.execute(select(Invoice))).scalars().all()
        assert len(invoices) == 1
        inv = invoices[0]
        assert inv.status == "draft"
        assert inv.service_period_start == date(2026, 4, 1)
        assert inv.service_period_end == date(2026, 4, 30)

        lines = (await session.execute(select(InvoiceLine).where(InvoiceLine.invoice_id == inv.id))).scalars().all()
        assert len(lines) == 2
        assert all(line.subscription_id == sid for line in lines)

        sub = await session.get(Subscription, sid)
        assert sub.billed_through == date(2026, 4, 30)
        assert sub.next_bill_date == date(2026, 5, 1)

        ch = (await session.execute(select(SubscriptionCharge).where(SubscriptionCharge.subscription_id == sid))).scalar_one()
        assert ch.period_id is not None

    # Next period bills without the already-billed charge.
    counts = await run_subscription_billing(factory, date(2026, 5, 1))
    assert counts["invoiced"] == 1
    async with factory() as session:
        invoices = (await session.execute(select(Invoice).order_by(Invoice.service_period_start))).scalars().all()
        assert len(invoices) == 2
        may_lines = (await session.execute(select(InvoiceLine).where(InvoiceLine.invoice_id == invoices[1].id))).scalars().all()
        assert len(may_lines) == 1
    await engine.dispose()


async def test_arrears_proration_end_date_and_paused_skip(test_engine, crm):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    cid = await _setup_org(factory)

    # Ends mid-period (15 Apr = 15 of 30 days -> 1500.00) and expires after billing.
    sid_end = await _make_sub(
        factory, cid, start_date=date(2026, 4, 1), end_date=date(2026, 4, 15),
        next_bill_date=date(2026, 5, 1), bill_timing="arrears",
    )
    sid_paused = await _make_sub(factory, cid, status="paused", next_bill_date=date(2026, 4, 1))

    counts = await run_subscription_billing(factory, date(2026, 5, 1))
    assert counts["invoiced"] == 1
    assert counts["skipped"] == 0

    async with factory() as session:
        sub = await session.get(Subscription, sid_end)
        assert sub.status == "expired"
        assert sub.next_bill_date is None
        line = (await session.execute(select(InvoiceLine))).scalar_one()
        assert Decimal(str(line.unit_price)) == Decimal("1500.00")
        assert (await session.get(Subscription, sid_paused)).billed_through is None


async def test_failure_isolation_and_retry(test_engine, crm):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    cid = await _setup_org(factory)
    bad_sid = await _make_sub(factory, cid, name="Broken", items=[])
    good_sid = await _make_sub(factory, cid, name="Healthy")

    counts = await run_subscription_billing(factory, date(2026, 4, 1))
    assert counts["failed"] == 1
    assert counts["invoiced"] == 1

    async with factory() as session:
        bad_period = (await session.execute(
            select(SubscriptionPeriod).where(SubscriptionPeriod.subscription_id == bad_sid)
        )).scalar_one()
        assert bad_period.status == "failed"
        assert "no items" in bad_period.error.lower()

        # Fix the subscription item; next run deletes failed claim and succeeds.
        session.add(SubscriptionItem(
            subscription_id=bad_sid, line_no=1, description="Fixed fee",
            quantity=Decimal("1.000"), unit_price=Decimal("1000.00"),
        ))
        await session.commit()

    retry_counts = await run_subscription_billing(factory, date(2026, 4, 1))
    assert retry_counts["invoiced"] == 1
    async with factory() as session:
        bad_period = (await session.execute(
            select(SubscriptionPeriod).where(SubscriptionPeriod.subscription_id == bad_sid)
        )).scalar_one()
        assert bad_period.status == "invoiced"
        assert bad_period.invoice_id is not None


async def test_issue_mode_setting_issues_invoice(test_engine, crm):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    cid = await _setup_org(factory)
    crm.customers[cid] = {
        "organization_id": str(TEST_ORG_ID), "id": str(cid), "code": f"C-{cid.hex[:6]}",
        "name": "Acme", "legal_name": "Acme Pvt Ltd", "client_type": "company", "country": "IN",
        "state_code": "29", "status": "active", "billing_address": json.dumps(ADDRESS), "version": 1,
    }
    sid = await _make_sub(factory, cid)
    async with factory() as session:
        session.add(FinanceSettings(organization_id=TEST_ORG_ID, subscription_invoice_mode="issue"))
        await session.commit()

    counts = await run_subscription_billing(factory, date(2026, 4, 1))
    assert counts["invoiced"] == 1
    async with factory() as session:
        inv = (await session.execute(select(Invoice))).scalar_one()
        assert inv.status == "issued"
        assert inv.invoice_no is not None


async def test_never_billed_subscription_starts_from_next_bill_date_not_start_date(test_engine, crm):
    """P5R.1 repro: hosting started 2024-01-15 with billing enabled for 2027-01-15 bills Jan 2027, not Jan 2024."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    cid = await _setup_org(factory)
    sid = await _make_sub(
        factory, cid, source="client_service", name="Copied hosting",
        start_date=date(2024, 1, 15), next_bill_date=date(2027, 1, 15), billed_through=None,
    )

    counts = await run_subscription_billing(factory, date(2027, 1, 15))
    assert counts["invoiced"] == 1
    async with factory() as session:
        inv = (await session.execute(select(Invoice))).scalar_one()
        assert inv.service_period_start == date(2027, 1, 15)
        assert inv.service_period_end == date(2027, 2, 14)
        sub = await session.get(Subscription, sid)
        assert sub.billed_through == date(2027, 2, 14)
        assert sub.next_bill_date == date(2027, 2, 15)


async def test_never_billed_arrears_subscription_bills_period_ending_before_next_bill_date(test_engine, crm):
    """P5R.1 arrears: started 2024-01-15 with arrears next_bill_date 2027-01-15 bills Dec 2026–Jan 2027, not 2024."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    cid = await _setup_org(factory)
    sid = await _make_sub(
        factory, cid, source="client_service", name="Copied arrears hosting",
        start_date=date(2024, 1, 15), next_bill_date=date(2027, 1, 15),
        billed_through=None, bill_timing="arrears",
    )

    counts = await run_subscription_billing(factory, date(2027, 1, 15))
    assert counts["invoiced"] == 1
    async with factory() as session:
        inv = (await session.execute(select(Invoice))).scalar_one()
        assert inv.service_period_start == date(2026, 12, 15)
        assert inv.service_period_end == date(2027, 1, 14)
        sub = await session.get(Subscription, sid)
        assert sub.billed_through == date(2027, 1, 14)
        assert sub.next_bill_date == date(2027, 2, 15)


async def test_non_claim_integrity_error_is_marked_failed_not_skipped(test_engine, crm, monkeypatch, caplog):
    """P5R.4: IntegrityError outside the period-claim insert must log and mark the period failed."""
    from sqlalchemy.exc import IntegrityError
    from services import recurring_runner

    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    cid = await _setup_org(factory)
    sid = await _make_sub(factory, cid)

    async def boom(*args, **kwargs):
        raise IntegrityError("INSERT INTO invoices ...", {}, Exception("UNIQUE constraint failed: invoices.invoice_no"))

    monkeypatch.setattr(recurring_runner, "create_draft", boom)

    with caplog.at_level("WARNING", logger="finance.recurring_runner"):
        outcome = await bill_one_subscription(factory, sid, date(2026, 4, 1))

    assert outcome == "failed"
    assert any("Failed to bill subscription" in rec.message for rec in caplog.records)
    async with factory() as session:
        period = (await session.execute(
            select(SubscriptionPeriod).where(SubscriptionPeriod.subscription_id == sid)
        )).scalar_one()
        assert period.status == "failed"
        assert "invoices.invoice_no" in period.error
