"""Tests for Money's subscriptions API, permissions, lifecycle, charges, and read-only contract terms (step 5.3)."""
from datetime import date, timedelta
from decimal import Decimal
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.customer import Customer
from models.recurring import Subscription, SubscriptionCharge, SubscriptionItem, SubscriptionPeriod
from models.vendor import Vendor
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def _seed_customer(test_engine, org_id=TEST_ORG_ID, name="Acme Corp") -> uuid.UUID:
    cid = uuid.uuid4()
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add(Customer(
            id=cid, organization_id=org_id, code=f"C-{cid.hex[:6]}", name=name,
            country="IN", state_code="10", status="active",
        ))
        await session.commit()
    return cid


async def _seed_vendor(test_engine, org_id=TEST_ORG_ID, name="HostCo") -> uuid.UUID:
    vid = uuid.uuid4()
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add(Vendor(
            id=vid, organization_id=org_id, code=f"V-{vid.hex[:6]}", name=name,
            vendor_type="cloud", status="active",
        ))
        await session.commit()
    return vid


async def test_subscription_crud_lifecycle_charges_and_org_scope(client_as, test_engine):
    cid = await _seed_customer(test_engine)
    vid = await _seed_vendor(test_engine)
    other_cid = await _seed_customer(test_engine, org_id=OTHER_ORG_ID, name="Other Co")

    writer = client_as("finance.subscription.read", "finance.subscription.write")

    # Validation: invoiced subscription needs at least one item
    bad = await writer.post(f"{BASE}/subscriptions", json={
        "customer_id": str(cid), "name": "Empty", "billing": "invoice", "period": "month", "items": [],
    })
    assert bad.status_code == 422

    # Validation: manual cannot use contract billing
    bad_billing = await writer.post(f"{BASE}/subscriptions", json={
        "customer_id": str(cid), "name": "Bad Billing", "billing": "contract", "period": "month",
        "items": [{"description": "Fee", "unit_price": "1000.00"}],
    })
    assert bad_billing.status_code == 422

    today = date.today()
    created = await writer.post(f"{BASE}/subscriptions", json={
        "customer_id": str(cid),
        "vendor_id": str(vid),
        "category": "Hosting",
        "name": "Managed Cloud",
        "reference_no": "HOST-001",
        "managed_by": "us",
        "billing": "invoice",
        "currency": "INR",
        "period": "year",
        "start_date": today.isoformat(),
        "renewal_date": (today + timedelta(days=20)).isoformat(),
        "auto_renew": True,
        "uplift_percent": "10.0000",
        "minimum_term_periods": 2,
        "notice_days": 30,
        "cost_amount": "6000.00",
        "cost_period": "year",
        "items": [{"description": "Annual hosting", "quantity": "1.000", "unit_price": "12000.00"}],
    })
    assert created.status_code == 201, created.text
    sub = created.json()
    assert sub["version"] == 1
    assert created.headers["ETag"] == '"1"'
    assert sub["customer_name"] == "Acme Corp"
    assert sub["vendor_name"] == "HostCo"
    assert sub["monthly_value"] == "1000.00"
    assert sub["period_amount"] == "12000.00"
    assert sub["next_bill_date"] == today.isoformat()
    assert sub["margin_summary"]["expected_cost_monthly"] == "500.00"

    # Filters
    listed = await writer.get(f"{BASE}/subscriptions", params={"category": "hosting", "renewal_within": 30, "q": "cloud"})
    assert listed.status_code == 200
    assert [r["id"] for r in listed.json()["data"]] == [sub["id"]]

    # Cross-org customer refused
    cross = await writer.post(f"{BASE}/subscriptions", json={
        "customer_id": str(other_cid), "name": "Cross", "billing": "none", "period": "month",
    })
    assert cross.status_code == 404

    # Optimistic locking on update
    assert (await writer.patch(f"{BASE}/subscriptions/{sub['id']}", json={"name": "New"})).status_code == 428
    assert (await writer.patch(
        f"{BASE}/subscriptions/{sub['id']}", json={"name": "New"}, headers={"If-Match": '"99"'}
    )).status_code == 412
    upd = await writer.patch(
        f"{BASE}/subscriptions/{sub['id']}",
        json={"name": "Managed Cloud Pro"},
        headers={"If-Match": '"1"'},
    )
    assert upd.status_code == 200
    assert upd.json()["version"] == 2
    assert upd.json()["name"] == "Managed Cloud Pro"

    # Add & remove charge
    ch = await writer.post(f"{BASE}/subscriptions/{sub['id']}/charges", json={
        "description": "Extra 100GB storage", "quantity": "2.000", "unit_price": "250.00",
    })
    assert ch.status_code == 201
    charge_id = ch.json()["id"]
    assert (await writer.delete(f"{BASE}/subscriptions/{sub['id']}/charges/{charge_id}")).status_code == 204

    # Billed charge cannot be removed
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        period = SubscriptionPeriod(
            id=uuid.uuid4(), subscription_id=uuid.UUID(sub["id"]),
            period_start=today, period_end=today + timedelta(days=30), status="invoiced",
        )
        session.add(period)
        await session.flush()
        billed_ch = SubscriptionCharge(
            id=uuid.uuid4(), subscription_id=uuid.UUID(sub["id"]),
            description="Already billed", quantity=Decimal("1.000"), unit_price=Decimal("100.00"),
            period_id=period.id,
        )
        session.add(billed_ch)
        await session.commit()
        billed_ch_id = billed_ch.id
    assert (await writer.delete(f"{BASE}/subscriptions/{sub['id']}/charges/{billed_ch_id}")).status_code == 409

    # Pause & resume
    paused = await writer.post(f"{BASE}/subscriptions/{sub['id']}/pause")
    assert paused.status_code == 200 and paused.json()["status"] == "paused"
    resumed = await writer.post(f"{BASE}/subscriptions/{sub['id']}/resume")
    assert resumed.status_code == 200 and resumed.json()["status"] == "active"

    # Renew with uplift (+10%)
    old_renewal = date.fromisoformat(sub["renewal_date"])
    renewed = await writer.post(f"{BASE}/subscriptions/{sub['id']}/renew", json={"apply_uplift": True})
    assert renewed.status_code == 200
    r_data = renewed.json()
    assert r_data["items"][0]["unit_price"] == "13200.00"
    assert date.fromisoformat(r_data["renewal_date"]) == date(old_renewal.year + 1, old_renewal.month, old_renewal.day)

    # Cancel emits notice and minimum term warnings (not a block)
    cancelled = await writer.post(f"{BASE}/subscriptions/{sub['id']}/cancel", json={
        "end_date": (today + timedelta(days=5)).isoformat(), "reason": "Customer requested",
    })
    assert cancelled.status_code == 200
    c_data = cancelled.json()
    assert c_data["status"] == "cancelled"
    assert len(c_data["warnings"]) == 2

    # Org scoping: another org cannot list or fetch it
    other = client_as("finance.subscription.read", "finance.subscription.write", org_id=OTHER_ORG_ID)
    other_list = await other.get(f"{BASE}/subscriptions")
    assert other_list.status_code == 200
    assert other_list.json()["data"] == []
    assert (await other.get(f"{BASE}/subscriptions/{sub['id']}")).status_code == 404


async def test_contract_term_subscription_is_read_only(client_as, test_engine):
    cid = await _seed_customer(test_engine)
    sid = uuid.uuid4()
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add(Subscription(
            id=sid, organization_id=TEST_ORG_ID, customer_id=cid, source="contract_term",
            contract_id=uuid.uuid4(), billing="contract", name="SEO Retainer", period="month",
            status="active", version=1,
        ))
        session.add(SubscriptionItem(
            subscription_id=sid, line_no=1, description="SEO fee", quantity=Decimal("1.000"),
            unit_price=Decimal("25000.00"),
        ))
        await session.commit()

    writer = client_as("finance.subscription.read", "finance.subscription.write")
    got = await writer.get(f"{BASE}/subscriptions/{sid}")
    assert got.status_code == 200
    assert got.json()["monthly_value"] == "25000.00"

    upd = await writer.patch(f"{BASE}/subscriptions/{sid}", json={"name": "Hack"}, headers={"If-Match": '"1"'})
    assert upd.status_code == 409
    assert "contract" in upd.json()["detail"]["message"].lower()

    assert (await writer.post(f"{BASE}/subscriptions/{sid}/pause")).status_code == 409
    assert (await writer.post(f"{BASE}/subscriptions/{sid}/resume")).status_code == 409
    assert (await writer.post(f"{BASE}/subscriptions/{sid}/cancel", json={})).status_code == 409
    assert (await writer.post(f"{BASE}/subscriptions/{sid}/renew", json={})).status_code == 409
    assert (await writer.post(f"{BASE}/subscriptions/{sid}/charges", json={
        "description": "Extra", "unit_price": "100.00",
    })).status_code == 409


async def test_customer_record_counts_include_subscriptions(async_client, test_engine):
    cid = await _seed_customer(test_engine)
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add(Subscription(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, customer_id=cid, source="manual",
            billing="none", name="Domain", period="year", status="active",
        ))
        await session.commit()

    res = await async_client.get(
        f"/api/finance/v1/internal/customers/{cid}/record-counts",
        params={"organization_id": str(TEST_ORG_ID)},
    )
    assert res.status_code == 200
    assert res.json()["subscriptions"] == 1


async def test_new_subscription_with_past_start_date_defaults_to_current_period(client_as, test_engine):
    """P5R.1: a new subscription with a past start_date defaults next_bill_date to the current period."""
    from finance.recurring import period_containing

    cid = await _seed_customer(test_engine)
    writer = client_as("finance.subscription.read", "finance.subscription.write")
    today = date.today()
    past_start = date(2024, 1, 15)
    cur_start, _cur_end = period_containing(past_start, today, "month")

    created = await writer.post(f"{BASE}/subscriptions", json={
        "customer_id": str(cid),
        "name": "Backdated Start",
        "billing": "invoice",
        "period": "month",
        "bill_timing": "advance",
        "start_date": past_start.isoformat(),
        "items": [{"description": "Fee", "unit_price": "1000.00"}],
    })
    assert created.status_code == 201, created.text
    assert created.json()["next_bill_date"] == cur_start.isoformat()


async def test_resume_advances_billing_past_paused_periods(client_as, test_engine):
    """P5R.2: resuming a paused subscription skips paused periods and resumes at the current period."""
    from finance.recurring import bill_date_for_period, period_containing

    cid = await _seed_customer(test_engine)
    writer = client_as("finance.subscription.read", "finance.subscription.write")
    today = date.today()
    start = date(2025, 1, 1)
    cur_start, cur_end = period_containing(start, today, "month")

    for timing in ("advance", "arrears"):
        created = await writer.post(f"{BASE}/subscriptions", json={
            "customer_id": str(cid),
            "name": f"Paused {timing}",
            "billing": "invoice",
            "period": "month",
            "bill_timing": timing,
            "start_date": start.isoformat(),
            "next_bill_date": date(2025, 3, 1).isoformat(),
            "items": [{"description": "Fee", "unit_price": "500.00"}],
        })
        assert created.status_code == 201, created.text
        sid = created.json()["id"]

        paused = await writer.post(f"{BASE}/subscriptions/{sid}/pause")
        assert paused.status_code == 200
        resumed = await writer.post(f"{BASE}/subscriptions/{sid}/resume")
        assert resumed.status_code == 200
        body = resumed.json()
        assert body["status"] == "active"
        assert body["billed_through"] == (cur_start - timedelta(days=1)).isoformat()
        assert body["next_bill_date"] == bill_date_for_period(cur_start, cur_end, timing).isoformat()


async def test_renew_active_subscription_keeps_due_bills(client_as, test_engine):
    """P5R.6: renewing an active subscription with bills due must not skip those periods."""
    cid = await _seed_customer(test_engine)
    sid = uuid.uuid4()
    billed_through = date(2026, 1, 31)
    due_date = date(2026, 2, 1)
    old_end = date(2026, 12, 31)
    old_renewal = date(2026, 12, 31)
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add(Subscription(
            id=sid,
            organization_id=TEST_ORG_ID,
            customer_id=cid,
            source="manual",
            billing="invoice",
            name="Annual Hosting",
            period="month",
            bill_timing="advance",
            currency="INR",
            start_date=date(2025, 1, 1),
            end_date=old_end,
            renewal_date=old_renewal,
            billed_through=billed_through,
            next_bill_date=due_date,
            uplift_percent=Decimal("10.0000"),
            status="active",
            version=1,
        ))
        session.add(SubscriptionItem(
            subscription_id=sid, line_no=1, description="Hosting",
            quantity=Decimal("1.000"), unit_price=Decimal("1000.00"),
        ))
        await session.commit()

    writer = client_as("finance.subscription.read", "finance.subscription.write")
    res = await writer.post(f"{BASE}/subscriptions/{sid}/renew", json={"apply_uplift": True})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "active"
    assert body["billed_through"] == billed_through.isoformat()
    assert body["next_bill_date"] == due_date.isoformat()
    assert body["end_date"] == date(2027, 1, 31).isoformat()
    assert body["renewal_date"] == date(2027, 1, 31).isoformat()
    assert body["items"][0]["unit_price"] == "1100.00"


async def test_renew_expired_subscription_restores_next_bill_date(client_as, test_engine):
    """P5R.6: renewing an expired subscription reactivates it and restores next_bill_date."""
    from finance.recurring import bill_date_for_period, period_bounds

    cid = await _seed_customer(test_engine)
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    start = date(2025, 1, 1)
    old_end = date(2025, 12, 31)
    next_start = old_end + timedelta(days=1)
    expected_start, expected_end = period_bounds(next_start, "year", anchor_day=start.day)

    created_ids: list[tuple[str, uuid.UUID]] = []
    async with factory() as session:
        for timing in ("advance", "arrears"):
            sid = uuid.uuid4()
            session.add(Subscription(
                id=sid,
                organization_id=TEST_ORG_ID,
                customer_id=cid,
                source="manual",
                billing="invoice",
                name=f"Expired {timing}",
                period="year",
                bill_timing=timing,
                currency="INR",
                start_date=start,
                end_date=old_end,
                renewal_date=old_end,
                billed_through=old_end,
                next_bill_date=None,
                status="expired",
                version=1,
            ))
            session.add(SubscriptionItem(
                subscription_id=sid, line_no=1, description="Annual plan",
                quantity=Decimal("1.000"), unit_price=Decimal("12000.00"),
            ))
            created_ids.append((timing, sid))
        await session.commit()

    writer = client_as("finance.subscription.read", "finance.subscription.write")
    for timing, sid in created_ids:
        res = await writer.post(f"{BASE}/subscriptions/{sid}/renew", json={})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["status"] == "active"
        assert body["end_date"] == date(2026, 12, 31).isoformat()
        assert body["renewal_date"] == date(2026, 12, 31).isoformat()
        assert body["billed_through"] == old_end.isoformat()
        assert body["next_bill_date"] == bill_date_for_period(expected_start, expected_end, timing).isoformat()


async def test_renew_expired_never_billed_subscription_defaults_to_current_period(client_as, test_engine):
    """P5R.6: renewing an expired subscription that was never billed picks the current period."""
    from finance.recurring import bill_date_for_period, period_containing

    cid = await _seed_customer(test_engine)
    today = date.today()
    past_start = date(2025, 1, 15)
    cur_start, cur_end = period_containing(past_start, today, "month")
    sid = uuid.uuid4()
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add(Subscription(
            id=sid,
            organization_id=TEST_ORG_ID,
            customer_id=cid,
            source="manual",
            billing="invoice",
            name="Expired never billed",
            period="month",
            bill_timing="advance",
            currency="INR",
            start_date=past_start,
            end_date=today,
            renewal_date=today,
            billed_through=None,
            next_bill_date=None,
            status="expired",
            version=1,
        ))
        session.add(SubscriptionItem(
            subscription_id=sid, line_no=1, description="Monthly plan",
            quantity=Decimal("1.000"), unit_price=Decimal("500.00"),
        ))
        await session.commit()

    writer = client_as("finance.subscription.read", "finance.subscription.write")
    res = await writer.post(f"{BASE}/subscriptions/{sid}/renew", json={})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "active"
    assert body["next_bill_date"] == bill_date_for_period(cur_start, cur_end, "advance").isoformat()
