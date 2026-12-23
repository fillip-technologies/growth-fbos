"""Advance billing recognised month by month (Money phase 8, step 8.9)."""
from datetime import date, timedelta
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import select

from models.invoice import Invoice, InvoiceLine
from models.recurring import Subscription
from services.deferred_income import month_weights, still_deferred
from tests.conftest import TEST_ORG_ID
from tests.test_finance_flow import BASE, TODAY, customer, draft, issue, key
from tests.test_fixed_assets import _balance

LAST_END = TODAY.replace(day=1) - timedelta(days=1)
LAST = LAST_END.strftime("%Y-%m")
# Three whole months ending with last month.
START = ((LAST_END.replace(day=1) - timedelta(days=1)).replace(day=1) - timedelta(days=1)).replace(day=1)


def test_full_months_weigh_the_same_and_part_months_by_days():
    weights = month_weights(date(2026, 1, 16), date(2026, 3, 31))
    assert weights == {"2026-01": Decimal(16) / 31, "2026-02": 1, "2026-03": 1}


async def _quarterly_invoice(client, crm, db_session, *, timing="advance") -> dict:
    """An issued invoice of 900 (plus GST) billing a quarter of a subscription."""
    buyer = customer(crm)
    invoice = await draft(client, buyer, price=900)
    sub = Subscription(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, customer_id=buyer, source="manual", billing="invoice",
        name="Care plan", period="quarter", status="active", bill_timing=timing,
    )
    db_session.add(sub)
    row = await db_session.get(Invoice, uuid.UUID(invoice["id"]))
    row.service_period_start, row.service_period_end = START, LAST_END
    line = await db_session.scalar(select(InvoiceLine).where(InvoiceLine.invoice_id == row.id))
    line.subscription_id = sub.id
    await db_session.commit()
    return await issue(client, invoice, START)


async def _switch_on(client) -> None:
    res = await client.patch(f"{BASE}/settings", json={"recognise_advance_billing_monthly": True})
    assert res.status_code == 200, res.text


async def _run(client) -> dict:
    res = await client.post(f"{BASE}/deferred-income/runs", json={"month": LAST})
    assert res.status_code == 200, res.text
    return res.json()


@pytest.mark.asyncio
async def test_the_value_waits_and_arrives_month_by_month(async_client, crm, db_session):
    await _switch_on(async_client)
    await _quarterly_invoice(async_client, crm, db_session)
    assert await _balance(async_client, "2310") == -900 and await _balance(async_client, "4000") == 0

    waiting = select(Invoice.id).where(Invoice.organization_id == TEST_ORG_ID, still_deferred())
    assert len((await db_session.execute(waiting)).all()) == 1
    assert await _run(async_client) == {"month": LAST, "posted": 3, "total": "900.00"}
    assert (await _run(async_client))["posted"] == 0

    assert await _balance(async_client, "2310") == 0 and await _balance(async_client, "4000") == -900
    # Fully released: the month-end run no longer reads it.
    assert (await db_session.execute(waiting)).all() == []


@pytest.mark.asyncio
async def test_a_credit_note_takes_from_what_is_still_deferred(async_client, crm, db_session):
    await _switch_on(async_client)
    invoice = await _quarterly_invoice(async_client, crm, db_session)

    note = await async_client.post(f"{BASE}/invoices/{invoice['id']}/credit-notes", json={"reason": "other"}, headers=key())

    assert note.status_code == 201, note.text
    assert await _balance(async_client, "2310") == 0 and await _balance(async_client, "4000") == 0
    assert (await _run(async_client))["posted"] == 0
    # Taken back in full by the note: nothing left to release, so it is not read again.
    assert (await db_session.execute(select(Invoice.id).where(Invoice.doc_type == "tax_invoice", still_deferred()))).all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("switched_on, timing", [(False, "advance"), (True, "arrears")])
async def test_otherwise_it_is_income_on_the_invoice(async_client, crm, db_session, switched_on, timing):
    if switched_on:
        await _switch_on(async_client)

    await _quarterly_invoice(async_client, crm, db_session, timing=timing)

    assert await _balance(async_client, "4000") == -900 and await _balance(async_client, "2310") == 0
