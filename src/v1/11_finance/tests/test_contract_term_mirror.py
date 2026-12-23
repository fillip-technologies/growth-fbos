"""Tests for mirroring Revenue recurring contract terms into Money (step 5.5, P5-a)."""
from datetime import date
import json
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.invoice import InvoiceLine
from models.recurring import Subscription
from tests.conftest import ADDRESS, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

INTERNAL = "/api/finance/v1/internal"


def _customer_body(cid: uuid.UUID, version: int = 1) -> dict:
    return {
        "organization_id": str(TEST_ORG_ID),
        "id": str(cid),
        "code": "C-001",
        "name": "Acme Corp",
        "legal_name": "Acme Corp Pvt Ltd",
        "client_type": "company",
        "country": "IN",
        "state_code": "29",
        "status": "active",
        "billing_address": json.dumps(ADDRESS),
        "version": version,
    }


async def test_contract_term_sync_idempotent_version_ordered_and_read_only(async_client, client_as, test_engine):
    cid = uuid.uuid4()
    term_id = uuid.uuid4()
    contract_id = uuid.uuid4()

    body_v2 = {
        "organization_id": str(TEST_ORG_ID),
        "id": str(term_id),
        "customer": _customer_body(cid),
        "contract_id": str(contract_id),
        "name": "SEO Retainer",
        "currency": "INR",
        "period": "month",
        "bill_timing": "advance",
        "prorate_first_period": True,
        "start_date": "2026-04-01",
        "end_date": "2027-03-31",
        "status": "active",
        "description": "Monthly SEO",
        "amount": "25000.00",
        "fee_type": "fixed",
        "version": 2,
    }
    res = await async_client.post(f"{INTERNAL}/subscriptions/contract-terms", json=body_v2)
    assert res.status_code == 200, res.text
    assert res.json() == {"id": str(term_id), "version": 2, "updated": True}

    # Older message ignored
    body_v1 = {**body_v2, "amount": "10000.00", "version": 1}
    res_old = await async_client.post(f"{INTERNAL}/subscriptions/contract-terms", json=body_v1)
    assert res_old.status_code == 200
    assert res_old.json() == {"id": str(term_id), "version": 2, "updated": False}

    # Money refuses edits on mirrored contract term
    writer = client_as("finance.subscription.read", "finance.subscription.write")
    got = await writer.get(f"/api/finance/v1/subscriptions/{term_id}")
    assert got.status_code == 200
    assert got.json()["source"] == "contract_term"
    assert got.json()["billing"] == "contract"
    assert got.json()["monthly_value"] == "25000.00"
    assert (await writer.patch(
        f"/api/finance/v1/subscriptions/{term_id}", json={"name": "Nope"}, headers={"If-Match": '"2"'}
    )).status_code == 409

    # Newer version updates
    body_v3 = {**body_v2, "amount": "30000.00", "status": "completed", "version": 3}
    res_new = await async_client.post(f"{INTERNAL}/subscriptions/contract-terms", json=body_v3)
    assert res_new.status_code == 200
    assert res_new.json()["updated"] is True
    got2 = await writer.get(f"/api/finance/v1/subscriptions/{term_id}")
    assert got2.json()["status"] == "expired"
    assert got2.json()["monthly_value"] == "30000.00"

    # Draft invoice from plan carries subscription_id on invoice lines
    sched_line_id = uuid.uuid4()
    draft_res = await async_client.post(f"{INTERNAL}/invoices", json={
        "organization_id": str(TEST_ORG_ID),
        "user_id": str(TEST_USER_ID),
        "customer": _customer_body(cid),
        "contract_id": str(contract_id),
        "schedule_line_id": str(sched_line_id),
        "currency": "INR",
        "service_period_start": "2026-04-01",
        "service_period_end": "2026-04-30",
        "lines": [{
            "description": "SEO Retainer April 2026",
            "subscription_id": str(term_id),
            "quantity": "1",
            "unit_price": "25000.00",
            "legacy_rate": "18",
        }],
    })
    assert draft_res.status_code == 201, draft_res.text
    inv_id = uuid.UUID(draft_res.json()["id"])
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        line = (await session.execute(select(InvoiceLine).where(InvoiceLine.invoice_id == inv_id))).scalar_one()
        assert line.subscription_id == term_id

    # Delete removes mirrored row
    del_res = await async_client.delete(
        f"{INTERNAL}/subscriptions/contract-terms/{term_id}",
        params={"organization_id": str(TEST_ORG_ID)},
    )
    assert del_res.status_code == 204
    async with factory() as session:
        assert await session.get(Subscription, term_id) is None
