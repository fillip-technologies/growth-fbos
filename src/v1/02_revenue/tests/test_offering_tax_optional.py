"""
Tax on an offering is only a default. An offering can have none; a quotation line can choose its
own category; with neither, the line takes the company's default category.
"""

import uuid

import httpx
import pytest

from tests.test_sales_flow import BASE, _accepted_proposal, _qualified_lead

pytestmark = pytest.mark.asyncio


async def _untaxed_offering(client: httpx.AsyncClient, **extra) -> dict:
    res = await client.post(
        f"{BASE}/offerings",
        json={
            "code": f"OFF-{uuid.uuid4().hex[:8]}",
            "name": "Support plan",
            "vertical_id": str(uuid.uuid4()),
            "list_price": {"amount": 1000.0, "currency": "INR"},
            **extra,
        },
    )
    assert res.status_code == 201, res.json()
    return res.json()


async def _opportunity(client: httpx.AsyncClient) -> str:
    converted = await _qualified_lead(client)
    opportunity_id = converted["opportunity"]["id"]
    await _accepted_proposal(client, opportunity_id)
    return opportunity_id


async def _quote(client: httpx.AsyncClient, opportunity_id: str, line: dict) -> httpx.Response:
    return await client.post(
        f"{BASE}/opportunities/{opportunity_id}/quotations",
        json={"valid_until": "2026-12-31", "items": [{"quantity": 1, **line}]},
    )


async def test_an_offering_needs_no_tax(async_client):
    offering = await _untaxed_offering(async_client)
    assert offering["tax_category_code"] is None
    assert offering["gst_rate"] is None


async def test_a_line_without_any_tax_takes_the_company_default(async_client):
    offering = await _untaxed_offering(async_client)
    res = await _quote(async_client, await _opportunity(async_client), {"offering_id": offering["id"]})
    assert res.status_code == 201, res.json()
    item = res.json()["items"][0]
    assert item["tax_category_code"] == "SVC_18"
    assert item["gst_rate"] == 18.0


async def test_a_line_can_choose_its_own_category(async_client):
    offering = await _untaxed_offering(async_client, tax_category_code="SVC_18")
    res = await _quote(async_client, await _opportunity(async_client), {"offering_id": offering["id"], "tax_category_code": "SVC_5"})
    assert res.status_code == 201, res.json()
    item = res.json()["items"][0]
    assert item["tax_category_code"] == "SVC_5"
    assert item["gst_rate"] == 5.0


async def test_a_line_without_a_choice_uses_the_offering_default(async_client):
    offering = await _untaxed_offering(async_client, tax_category_code="SVC_5")
    res = await _quote(async_client, await _opportunity(async_client), {"offering_id": offering["id"]})
    assert res.status_code == 201, res.json()
    assert res.json()["items"][0]["tax_category_code"] == "SVC_5"


async def test_a_revision_keeps_the_line_choice(async_client):
    offering = await _untaxed_offering(async_client)
    opportunity_id = await _opportunity(async_client)
    first = (await _quote(async_client, opportunity_id, {"offering_id": offering["id"], "tax_category_code": "SVC_5"})).json()
    res = await async_client.post(f"{BASE}/opportunities/{opportunity_id}/quotations", json={"copy_from": first["id"]})
    assert res.status_code == 201, res.json()
    assert res.json()["items"][0]["tax_category_code"] == "SVC_5"


async def test_an_unknown_line_category_is_refused(async_client):
    offering = await _untaxed_offering(async_client)
    res = await _quote(async_client, await _opportunity(async_client), {"offering_id": offering["id"], "tax_category_code": "NOPE"})
    assert res.status_code in (400, 422), res.json()


async def test_the_offering_default_can_be_changed_and_cleared(async_client):
    offering = await _untaxed_offering(async_client, gst_rate=18.0, sac_code="998313")
    path = f"{BASE}/offerings/{offering['id']}"

    res = await async_client.patch(path, json={"tax_category_code": "SVC_5"})
    assert res.status_code == 200, res.json()
    assert (res.json()["tax_category_code"], res.json()["gst_rate"]) == ("SVC_5", 5.0)

    res = await async_client.patch(path, json={"tax_category_code": None, "sac_code": None})
    assert res.status_code == 200, res.json()
    body = res.json()
    assert (body["tax_category_code"], body["gst_rate"], body["sac_code"]) == (None, None, None)


async def test_an_unknown_offering_default_is_refused(async_client):
    offering = await _untaxed_offering(async_client)
    res = await async_client.patch(f"{BASE}/offerings/{offering['id']}", json={"tax_category_code": "NOPE"})
    assert res.status_code in (400, 422), res.json()
