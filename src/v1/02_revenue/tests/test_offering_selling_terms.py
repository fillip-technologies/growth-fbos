"""
An offering sold as ongoing work (billing_model "recurring") carries selling terms: how often it
is billed, when, part months, minimum term, notice, how the fee is worked out and what one period
includes. They are defaults that new quotations copy (retainer plan 6b, Q-R18, Q-R19).
"""

import uuid

import httpx
import pytest

from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio


async def _create(client: httpx.AsyncClient, **extra) -> httpx.Response:
    return await client.post(
        f"{BASE}/offerings",
        json={
            "code": f"OFF-{uuid.uuid4().hex[:8]}",
            "name": "Social media management",
            "vertical_id": str(uuid.uuid4()),
            "list_price": {"amount": 40000.0, "currency": "INR"},
            **extra,
        },
    )


async def test_a_recurring_offering_gets_monthly_in_advance_by_default(async_client):
    res = await _create(
        async_client,
        billing_model="recurring",
        unit="month",
        minimum_term_periods=6,
        notice_days=30,
        inclusions=[{"label": "Instagram posts", "quantity": 12, "task_key": "post"}, {"label": "Monthly report"}],
    )
    assert res.status_code == 201, res.json()
    body = res.json()
    assert (body["billing_period"], body["bill_timing"], body["prorate_first_period"]) == ("month", "advance", True)
    assert (body["minimum_term_periods"], body["notice_days"], body["fee_type"]) == (6, 30, "fixed")
    assert body["inclusions"] == [{"label": "Instagram posts", "quantity": 12, "task_key": "post"}, {"label": "Monthly report", "quantity": None, "task_key": None}]


async def test_a_one_time_offering_has_no_recurring_terms(async_client):
    body = (await _create(async_client)).json()
    assert body["billing_period"] is None
    assert body["inclusions"] == []
    res = await _create(async_client, billing_period="month")
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "OFFERING_TERMS_INVALID"
    assert res.json()["detail"]["meta"] == {"field": "billing_period"}


async def test_percent_of_spend_needs_its_percentage(async_client):
    res = await _create(async_client, billing_model="recurring", fee_type="percent_of_spend")
    assert res.status_code == 422
    assert res.json()["detail"]["meta"] == {"field": "fee_percent"}
    res = await _create(
        async_client, billing_model="recurring", fee_type="percent_of_spend", fee_percent=15, minimum_fee={"amount": 10000, "currency": "INR"}
    )
    assert res.status_code == 201, res.json()
    assert res.json()["fee_percent"] == 15.0
    assert res.json()["minimum_fee"]["amount"] == "10000.00"


async def test_two_inclusions_cannot_count_the_same_task(async_client):
    res = await _create(
        async_client, billing_model="recurring", inclusions=[{"label": "Posts", "task_key": "post"}, {"label": "More posts", "task_key": "post"}]
    )
    assert res.status_code == 422
    assert res.json()["detail"]["meta"] == {"field": "inclusions"}


async def test_price_model_template_and_terms_can_change(async_client):
    offering = (await _create(async_client)).json()
    res = await async_client.patch(
        f"{BASE}/offerings/{offering['id']}",
        json={
            "billing_model": "recurring",
            "unit": "month",
            "list_price": {"amount": 45000, "currency": "INR"},
            "default_work_template_code": "SMM_RETAINER",
            "bill_timing": "arrears",
            "minimum_term_periods": 3,
        },
    )
    assert res.status_code == 200, res.json()
    body = res.json()
    assert (body["billing_model"], body["unit"], body["list_price"]["amount"]) == ("recurring", "month", "45000.00")
    assert (body["default_work_template_code"], body["billing_period"], body["bill_timing"]) == ("SMM_RETAINER", "month", "arrears")

    # Sold as one-time again: its recurring terms go.
    res = await async_client.patch(f"{BASE}/offerings/{offering['id']}", json={"billing_model": "one_time"})
    assert res.status_code == 200, res.json()
    body = res.json()
    assert (body["billing_period"], body["bill_timing"], body["minimum_term_periods"]) == (None, None, None)


async def test_spend_fees_are_for_ongoing_offerings_only(async_client):
    res = await _create(async_client, fee_type="spend_rebill")
    assert res.status_code == 422
    assert res.json()["detail"]["meta"] == {"field": "fee_type"}
    offering = (await _create(async_client, billing_model="recurring", fee_type="percent_of_spend", fee_percent=10)).json()
    res = await async_client.patch(f"{BASE}/offerings/{offering['id']}", json={"fee_type": "fixed"})
    assert res.status_code == 200, res.json()
    assert res.json()["fee_percent"] is None
