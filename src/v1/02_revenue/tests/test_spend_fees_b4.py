"""
B4: recurring fees worked out from ad spend. Billing back the spend we paid, or a percentage of all
spend with a minimum; spend is that of campaigns on the contract's projects (Q-R21), drafted the
company's `spend_wait_days` after the period (Q-R22); no spend to bill back drafts nothing (Q-R23).
"""

from datetime import date, timedelta
from decimal import Decimal
import uuid

import httpx
import pydantic
import pytest

from exceptions import DeliveryServiceUnavailableError
from finance.billing.strategies import ContractFacts, TermFacts, plan_recurring, spend_fee_amount
from models.client import Client
from schemas.contract import PaymentTermInput
from services.billing_schedule_service import draft_due_fees
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_finance_flow import TODAY, accepted_contract, amount
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio

THIS_MONTH = TODAY.replace(day=1)
LAST_MONTH = (THIS_MONTH - timedelta(days=1)).replace(day=1)
MID_LAST_MONTH = LAST_MONTH.replace(day=10)


def _term(**extra) -> TermFacts:
    return TermFacts(id=None, seq=1, trigger_type="recurring", **extra)


# ------------------------------------------------------------------ planning and amounts


def test_spend_fees_are_billed_after_their_period():
    facts = ContractFacts(date(2027, 1, 17), None, Decimal(0), "INR", plan_through=date(2027, 2, 28))
    rebill = plan_recurring(facts, _term(fee_type="spend_rebill", bill_timing="advance"))
    assert [(line.due_date, line.amount, line.description) for line in rebill] == [
        (date(2027, 2, 1), Decimal("0.00"), "Ad spend for January 2027"),
        (date(2027, 3, 1), Decimal("0.00"), "Ad spend for February 2027"),
    ]
    percent = plan_recurring(
        facts, _term(fee_type="percent_of_spend", fee_percent=Decimal("15.0000"), minimum_fee=Decimal("31000"))
    )
    # The minimum, cut to the 15 of 31 days served in January.
    assert [line.amount for line in percent] == [Decimal("15000.00"), Decimal("31000.00")]
    assert percent[0].description == "Management fee for January 2027 (15% of ad spend)"
    no_cut = plan_recurring(
        facts, _term(fee_type="percent_of_spend", fee_percent=Decimal(10), minimum_fee=Decimal("31000"), prorate=False)
    )
    assert no_cut[0].amount == Decimal("31000.00")


def test_spend_fee_amounts():
    rebill = _term(fee_type="spend_rebill")
    assert spend_fee_amount(rebill, Decimal(0), Decimal(500), Decimal("1234.567"), "INR") == Decimal("1234.57")
    percent = _term(fee_type="percent_of_spend", fee_percent=Decimal(15))
    assert spend_fee_amount(percent, Decimal(15000), Decimal(60000), Decimal(40000), "INR") == Decimal(15000)  # minimum
    assert spend_fee_amount(percent, Decimal(15000), Decimal(100000), Decimal(100000), "INR") == Decimal("30000.00")


def test_spend_fee_terms_are_checked():
    money = {"amount": 1000, "currency": "INR"}
    term = PaymentTermInput(seq=1, trigger_type="recurring", fee_type="spend_rebill", amount=money, bill_timing="advance")
    assert term.amount is None and term.bill_timing == "arrears"
    with pytest.raises(pydantic.ValidationError):
        PaymentTermInput(seq=1, trigger_type="recurring", fee_type="percent_of_spend")
    with pytest.raises(pydantic.ValidationError):
        PaymentTermInput(seq=1, trigger_type="recurring", amount=money, fee_percent=10)
    with pytest.raises(pydantic.ValidationError):
        PaymentTermInput(seq=1, trigger_type="advance", percent=100, fee_type="spend_rebill")
    fixed = PaymentTermInput(seq=1, trigger_type="recurring", amount=money)
    assert fixed.fee_type == "fixed" and fixed.bill_timing == "advance"


# ------------------------------------------------------------------ billing from recorded spend


async def _campaign_with_spend(client: httpx.AsyncClient, db_session, project_id: uuid.UUID, paid_by: str, spend: float) -> None:
    customer = Client(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code=f"CL-{uuid.uuid4().hex[:6]}", name="Ads customer",
        legal_name="Ads customer", client_type="sme", status="active", owner_user_id=TEST_USER_ID,
    )
    db_session.add(customer)
    await db_session.commit()
    campaign = await client.post(f"{BASE}/campaigns", json={
        "name": f"Ads {paid_by}", "platform": "meta", "client_id": str(customer.id),
        "project_id": str(project_id), "spend_paid_by": paid_by,
    })
    assert campaign.status_code == 201, campaign.text
    daily = await client.post(
        f"{BASE}/campaigns/{campaign.json()['id']}/daily", json={"metric_date": MID_LAST_MONTH.isoformat(), "spend": spend}
    )
    assert daily.status_code == 200, daily.text


async def _spend_contract(client: httpx.AsyncClient, fake_documents, fake_delivery, term: dict) -> tuple[dict, uuid.UUID]:
    contract = await accepted_contract(client, fake_documents, [{"seq": 1, "trigger_type": "recurring", **term}], start=LAST_MONTH)
    project_id = uuid.uuid4()
    fake_delivery.contract_projects[uuid.UUID(contract["id"])] = [project_id]
    return contract, project_id


async def _lines(client: httpx.AsyncClient, contract: dict) -> list[dict]:
    [schedule] = (await client.get(f"{BASE}/billing-schedules", params={"contract_id": contract["id"]})).json()
    return schedule["lines"]


async def test_spend_we_paid_is_billed_back_after_the_wait(async_client, fake_documents, fake_delivery, db_session):
    contract, project_id = await _spend_contract(async_client, fake_documents, fake_delivery, {"fee_type": "spend_rebill"})
    assert contract["payment_terms"][0]["fee_type"] == "spend_rebill"
    await _campaign_with_spend(async_client, db_session, project_id, "agency", 12345.5)
    await _campaign_with_spend(async_client, db_session, project_id, "client", 99999)  # the customer paid: not billed
    await _campaign_with_spend(async_client, db_session, uuid.uuid4(), "agency", 777)  # another project

    last_month = (await _lines(async_client, contract))[0]
    assert last_month["due_date"] == THIS_MONTH.isoformat() and amount(last_month["amount"]) == "0.00"

    assert await draft_due_fees(db_session, THIS_MONTH + timedelta(days=2), fake_delivery) == 0  # waits 3 days
    assert await draft_due_fees(db_session, THIS_MONTH + timedelta(days=3), fake_delivery) == 1
    last_month = (await _lines(async_client, contract))[0]
    assert last_month["status"] == "invoiced" and amount(last_month["amount"]) == "12345.50"
    invoice = (await async_client.get(f"{BASE}/invoices/{last_month['invoice_id']}")).json()
    assert invoice["status"] == "draft"


async def test_no_spend_to_bill_back_drafts_nothing(async_client, fake_documents, fake_delivery, db_session):
    contract, _ = await _spend_contract(async_client, fake_documents, fake_delivery, {"fee_type": "spend_rebill"})
    assert await draft_due_fees(db_session, THIS_MONTH + timedelta(days=3), fake_delivery) == 0
    await db_session.commit()
    line = (await _lines(async_client, contract))[0]
    assert line["status"] == "no_spend" and line["billable"] is False and line["invoice_id"] is None
    assert await draft_due_fees(db_session, THIS_MONTH + timedelta(days=3), fake_delivery) == 0  # not tried again

    # Billing it by hand counts again: still nothing to bill.
    res = await async_client.post(
        f"{BASE}/billing-schedules/{line['schedule_id']}/lines/{line['id']}/invoices", headers={"Idempotency-Key": "b4-1"}
    )
    assert res.status_code == 409 and res.json()["detail"]["code"] == "NO_SPEND_TO_BILL"


async def test_percent_of_spend_with_a_minimum(async_client, fake_documents, fake_delivery, db_session):
    term = {"fee_type": "percent_of_spend", "fee_percent": 15, "minimum_fee": {"amount": 5000, "currency": "INR"}}
    contract, project_id = await _spend_contract(async_client, fake_documents, fake_delivery, term)
    assert contract["payment_terms"][0]["fee_percent"] == 15
    assert contract["payment_terms"][0]["minimum_fee"] == {"amount": "5000.00", "currency": "INR"}
    await _campaign_with_spend(async_client, db_session, project_id, "client", 60000)
    await _campaign_with_spend(async_client, db_session, project_id, "agency", 40000)

    line = (await _lines(async_client, contract))[0]
    assert amount(line["amount"]) == "5000.00"  # the minimum until the spend is counted
    res = await async_client.post(
        f"{BASE}/billing-schedules/{line['schedule_id']}/lines/{line['id']}/invoices", headers={"Idempotency-Key": "b4-2"}
    )
    assert res.status_code == 201, res.json()
    line = (await _lines(async_client, contract))[0]
    assert amount(line["amount"]) == "15000.00"  # 15% of 100,000


async def test_spend_fee_waits_when_projects_cant_be_looked_up(async_client, fake_documents, fake_delivery, db_session):
    contract, project_id = await _spend_contract(async_client, fake_documents, fake_delivery, {"fee_type": "spend_rebill"})
    await _campaign_with_spend(async_client, db_session, project_id, "agency", 100)
    fake_delivery.refusal = DeliveryServiceUnavailableError()
    assert await draft_due_fees(db_session, THIS_MONTH + timedelta(days=3), fake_delivery) == 0
    line = (await _lines(async_client, contract))[0]
    assert line["status"] == "planned"  # tried again next time
    res = await async_client.post(
        f"{BASE}/billing-schedules/{line['schedule_id']}/lines/{line['id']}/invoices", headers={"Idempotency-Key": "b4-3"}
    )
    assert res.status_code == 409 and res.json()["detail"]["code"] == "SPEND_LOOKUP_UNAVAILABLE"


async def test_the_wait_is_a_company_setting(async_client: httpx.AsyncClient):
    res = await async_client.patch(f"{BASE}/finance-settings", json={"spend_wait_days": 5}, headers={"If-Match": '"0"'})
    assert res.status_code == 200, res.json()
    assert res.json()["spend_wait_days"] == 5
    bad = await async_client.patch(f"{BASE}/finance-settings", json={"spend_wait_days": 40}, headers={"If-Match": '"1"'})
    assert bad.status_code == 422


async def test_a_spend_fee_is_not_billed_before_its_period_ends(async_client, fake_documents, fake_delivery):
    contract, _ = await _spend_contract(async_client, fake_documents, fake_delivery, {"fee_type": "spend_rebill"})
    this_month = (await _lines(async_client, contract))[1]
    res = await async_client.post(
        f"{BASE}/billing-schedules/{this_month['schedule_id']}/lines/{this_month['id']}/invoices", headers={"Idempotency-Key": "b4-4"}
    )
    assert res.status_code == 409 and res.json()["detail"]["code"] == "SPEND_PERIOD_NOT_OVER"
