"""
A quotation line for an offering sold as ongoing work keeps a copy of the offering's selling terms,
and the quotation shows one-time and per-period money apart, with the deal's value (retainer plan
6b, Q-R19, Q-R20).
"""

import uuid

import httpx
import pytest

from schemas.quotation import QuotationResponse
from services.pdf_render import Party, quotation_html
from tests.test_sales_flow import BASE, _accepted_proposal, _qualified_lead

pytestmark = pytest.mark.asyncio


async def _offering(client: httpx.AsyncClient, price: float, **extra) -> dict:
    res = await client.post(
        f"{BASE}/offerings",
        json={
            "code": f"OFF-{uuid.uuid4().hex[:8]}",
            "name": "Offering",
            "vertical_id": str(uuid.uuid4()),
            "list_price": {"amount": price, "currency": "INR"},
            **extra,
        },
    )
    assert res.status_code == 201, res.json()
    return res.json()


async def _retainer_quote(client: httpx.AsyncClient) -> tuple[dict, dict, str]:
    retainer = await _offering(
        client, 40000, billing_model="recurring", unit="month", minimum_term_periods=6, notice_days=30,
        inclusions=[{"label": "Instagram posts", "quantity": 12, "task_key": "post"}],
    )
    setup = await _offering(client, 25000)
    opportunity_id = (await _qualified_lead(client))["opportunity"]["id"]
    await _accepted_proposal(client, opportunity_id)
    res = await client.post(
        f"{BASE}/opportunities/{opportunity_id}/quotations",
        json={"valid_until": "2026-12-31", "items": [
            {"offering_id": retainer["id"], "quantity": 1},
            {"offering_id": setup["id"], "quantity": 1},
        ]},
    )
    assert res.status_code == 201, res.json()
    return res.json(), retainer, opportunity_id


async def test_a_recurring_line_copies_its_terms_and_totals_are_split(async_client):
    quote, _, _ = await _retainer_quote(async_client)
    monthly, once = quote["items"]
    assert monthly["billing_model"] == "recurring"
    assert monthly["terms"]["billing_period"] == "month"
    assert monthly["terms"]["minimum_term_periods"] == 6
    assert monthly["terms"]["inclusions"][0]["label"] == "Instagram posts"
    assert once["terms"] is None

    totals = quote["totals"]
    assert totals["one_time_total"]["amount"] == "25000.00"
    assert totals["recurring_totals"] == [{"billing_period": "month", "amount": {"amount": "40000.00", "currency": "INR"}}]
    assert totals["deal_value"]["amount"] == "265000.00"  # 25,000 + 40,000 × 6


async def test_the_deal_value_is_the_opportunity_expected_value(async_client):
    _, _, opportunity_id = await _retainer_quote(async_client)
    opportunity = (await async_client.get(f"{BASE}/opportunities/{opportunity_id}")).json()
    assert float(opportunity["expected_value"]["amount"]) == 265000


async def test_changing_the_offering_later_leaves_the_quotation_alone(async_client):
    quote, retainer, _ = await _retainer_quote(async_client)
    res = await async_client.patch(f"{BASE}/offerings/{retainer['id']}", json={"minimum_term_periods": 12, "notice_days": 60})
    assert res.status_code == 200, res.json()
    again = (await async_client.get(f"{BASE}/quotations/{quote['id']}")).json()
    assert again["items"][0]["terms"]["minimum_term_periods"] == 6
    assert again["totals"]["deal_value"]["amount"] == "265000.00"


async def test_a_one_time_quotation_is_unchanged(async_client):
    offering = await _offering(async_client, 50000)
    opportunity_id = (await _qualified_lead(async_client))["opportunity"]["id"]
    await _accepted_proposal(async_client, opportunity_id)
    quote = (await async_client.post(
        f"{BASE}/opportunities/{opportunity_id}/quotations",
        json={"valid_until": "2026-12-31", "items": [{"offering_id": offering["id"], "quantity": 2}]},
    )).json()
    assert quote["totals"]["recurring_totals"] == []
    assert quote["totals"]["deal_value"]["amount"] == quote["totals"]["one_time_total"]["amount"] == "100000.00"


async def test_the_pdf_says_per_month_and_what_is_included(async_client):
    quote, _, _ = await _retainer_quote(async_client)
    html = quotation_html(None, Party(name="Customer", lines=(), gstin=None), QuotationResponse.model_validate(quote), None, True)
    assert "per month · minimum 6 months · 30 days&#x27; notice" in html
    assert "Includes each month: 12 Instagram posts" in html
    assert "Every month: INR 40,000.00" in html
