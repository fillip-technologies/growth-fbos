"""Whole-life reads for the project money view (data import plan, D): contract billing totals and ad spend we paid."""
from datetime import date
from decimal import Decimal
import uuid

import pytest

from dependencies import get_actor
from main import app
from models.client import Client
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.helpers import accepted_contract
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio

OTHER_ORG_ID = uuid.uuid4()


async def _contract(async_client, fake_documents, amount=40000) -> dict:
    return await accepted_contract(async_client, fake_documents, [
        {"seq": 1, "trigger_type": "recurring", "amount": {"amount": amount, "currency": "INR"}},
    ])


def _invoice(fake_finance, contract, client_id, day, *, taxable, grand, settled=0, status="issued", doc_type="tax_invoice", original=None):
    return fake_finance.add_invoice(
        client_id=uuid.UUID(client_id), contract_id=uuid.UUID(contract["id"]) if not original else None, doc_type=doc_type,
        status=status, taxable_total=taxable, grand_total=grand, amount_settled=settled, balance_due=grand - settled,
        issue_date=day, original_invoice_id=original,
    )


async def test_totals_cover_the_whole_life_with_gst_credit_notes_and_drafts(async_client, fake_documents, fake_finance):
    contract = await _contract(async_client, fake_documents)
    client_id = contract["client"]["id"] if isinstance(contract.get("client"), dict) else contract["client_id"]
    # three years apart: a month window of 24 could never hold them
    first = _invoice(fake_finance, contract, client_id, date(2023, 1, 5), taxable=10000, grand=11800, settled=11800, status="paid")
    _invoice(fake_finance, contract, client_id, date(2026, 6, 5), taxable=20000, grand=23600, settled=5000, status="partially_paid")
    _invoice(fake_finance, contract, client_id, date(2026, 7, 5), taxable=7000, grand=8260, status="draft")
    _invoice(fake_finance, contract, client_id, date(2026, 8, 5), taxable=1000, grand=1180, doc_type="credit_note", original=first)

    res = await async_client.get(f"{BASE}/contract-billing-totals", params={"contract_id": contract["id"]})
    assert res.status_code == 200, res.text
    [row] = res.json()["data"]
    assert row["contract_id"] == contract["id"] and row["currency"] == "INR"
    assert row["fees_billed"] == 29000  # 10000 + 20000 - 1000 credited; the draft is not income
    assert row["gst"] == 1800 + 3600 - 180
    assert row["drafted"] == 7000
    assert row["paid"] == 16800 and row["balance_due"] == 18600


async def test_many_contracts_are_one_read_and_other_companies_are_left_out(async_client, fake_documents, fake_finance):
    one, two = await _contract(async_client, fake_documents), await _contract(async_client, fake_documents)
    client_one = one["client"]["id"] if isinstance(one.get("client"), dict) else one["client_id"]
    _invoice(fake_finance, one, client_one, date(2026, 6, 5), taxable=100, grand=118)
    asked = [one["id"], two["id"], str(uuid.uuid4())]
    seen = []
    original = fake_finance.contract_invoices

    async def counted(org, ids):
        seen.append(list(ids))
        return await original(org, ids)

    fake_finance.contract_invoices = counted
    res = await async_client.get(f"{BASE}/contract-billing-totals", params=[("contract_id", c) for c in asked])
    assert res.status_code == 200
    assert {r["contract_id"]: r["fees_billed"] for r in res.json()["data"]} == {one["id"]: 100, two["id"]: 0}
    assert len(seen) == 1  # one read of the invoices for all contracts
    other = await async_client.get(
        f"{BASE}/contract-billing-totals", params={"contract_id": one["id"]}, headers={"X-Organization-Id": str(OTHER_ORG_ID)}
    )
    assert other.status_code == 200 and other.json()["data"] == []


async def test_more_than_200_contracts_are_refused(async_client):
    res = await async_client.get(f"{BASE}/contract-billing-totals", params=[("contract_id", str(uuid.uuid4())) for _ in range(201)])
    assert res.status_code == 422 and res.json()["detail"]["code"] == "TOO_MANY_CONTRACTS"


async def _campaign(async_client, db_session, project_id, paid_by, currency, spends):
    customer = Client(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code=f"CL-{uuid.uuid4().hex[:6]}", name="Ads", legal_name="Ads",
        client_type="sme", status="active", owner_user_id=TEST_USER_ID,
    )
    db_session.add(customer)
    await db_session.commit()
    res = await async_client.post(f"{BASE}/campaigns", json={
        "name": f"Ads {paid_by}", "platform": "meta", "client_id": str(customer.id), "project_id": str(project_id),
        "spend_paid_by": paid_by, "currency": currency,
    })
    assert res.status_code == 201, res.text
    for day, amount in spends:
        daily = await async_client.post(f"{BASE}/campaigns/{res.json()['id']}/daily", json={"metric_date": day, "spend": amount})
        assert daily.status_code == 200, daily.text


async def test_lifetime_spend_is_what_we_paid_by_currency_over_any_months(async_client, db_session):
    mine, other = uuid.uuid4(), uuid.uuid4()
    await _campaign(async_client, db_session, mine, "agency", "INR", [("2022-03-01", 1000), ("2026-05-01", 2500)])
    await _campaign(async_client, db_session, mine, "client", "INR", [("2026-05-01", 9999)])  # the customer paid it
    await _campaign(async_client, db_session, mine, "agency", "USD", [("2026-05-02", 40)])
    await _campaign(async_client, db_session, other, "agency", "INR", [("2026-05-01", 77)])

    res = await async_client.get(f"{BASE}/campaigns/lifetime-spend", params=[("project_id", str(mine)), ("project_id", str(uuid.uuid4()))])
    assert res.status_code == 200, res.text
    assert res.json()["data"] == [{"project_id": str(mine), "spend_paid_by_agency": {"INR": 3500.0, "USD": 40.0}}]
    assert (await async_client.get(f"{BASE}/campaigns/lifetime-spend", params=[("project_id", str(uuid.uuid4())) for _ in range(201)])).status_code == 422


async def _as(*codes):
    async def actor():
        return Actor(user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="employee", name="X", permissions=frozenset(codes))
    app.dependency_overrides[get_actor] = actor


async def test_both_reads_need_their_permission(async_client):
    await _as(permissions.CAMPAIGN_READ)
    assert (await async_client.get(f"{BASE}/contract-billing-totals", params={"contract_id": str(uuid.uuid4())})).status_code == 403
    assert (await async_client.get(f"{BASE}/campaigns/lifetime-spend", params={"project_id": str(uuid.uuid4())})).status_code == 200
    await _as(permissions.BILLING_SCHEDULE_READ)
    assert (await async_client.get(f"{BASE}/campaigns/lifetime-spend", params={"project_id": str(uuid.uuid4())})).status_code == 403
    assert (await async_client.get(f"{BASE}/contract-billing-totals", params={"contract_id": str(uuid.uuid4())})).status_code == 200
