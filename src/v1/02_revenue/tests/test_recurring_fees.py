"""
A recurring payment term bills a fee every calendar period for as long as the contract runs, with no
end date needed (retainer plan B1, Q-R5, Q-R7): in advance or after the period, a part first period
billed for its days, the next period's line made ahead as time passes, each period once.
"""

from datetime import date
from decimal import Decimal

import httpx
import pytest

from finance.billing.strategies import ContractFacts, TermFacts, calendar_periods, plan_recurring
from services.billing_schedule_service import extend_recurring_lines, plan_through
from tests.helpers import TODAY, accepted_contract, amount
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio

FEE = Decimal("31000")


def _facts(start: date, end: date | None = None, through: date | None = None) -> ContractFacts:
    return ContractFacts(start, end, Decimal(0), "INR", plan_through=through)


def _term(**extra) -> TermFacts:
    return TermFacts(id=None, seq=1, trigger_type="recurring", amount=FEE, **extra)


def test_periods_are_calendar_months_quarters_or_years():
    assert calendar_periods(date(2027, 1, 10), 1, date(2027, 2, 28)) == [
        (date(2027, 1, 1), date(2027, 1, 31)), (date(2027, 2, 1), date(2027, 2, 28)),
    ]
    assert calendar_periods(date(2027, 2, 5), 3, date(2027, 6, 1))[1] == (date(2027, 5, 1), date(2027, 7, 31))


def test_a_part_first_month_is_billed_for_its_days_in_advance():
    lines = plan_recurring(_facts(date(2027, 1, 17), through=date(2027, 2, 28)), _term())
    assert [(line.period_start, line.period_end, line.due_date, line.amount) for line in lines] == [
        (date(2027, 1, 17), date(2027, 1, 31), date(2027, 1, 17), Decimal("15000.00")),  # 15 of 31 days
        (date(2027, 2, 1), date(2027, 2, 28), date(2027, 2, 1), FEE),
    ]
    assert lines[0].description == "Services for January 2027"


def test_after_the_period_and_without_proration():
    lines = plan_recurring(_facts(date(2027, 1, 17), through=date(2027, 1, 31)), _term(bill_timing="arrears", prorate=False))
    assert [(line.due_date, line.amount) for line in lines] == [(date(2027, 2, 1), FEE)]


def test_it_stops_with_the_contract_and_bills_the_last_part_month():
    lines = plan_recurring(_facts(date(2027, 1, 1), end=date(2027, 2, 14), through=date(2027, 6, 30)), _term())
    assert [(line.period_end, line.amount) for line in lines] == [(date(2027, 1, 31), FEE), (date(2027, 2, 14), Decimal("15500.00"))]


def test_plans_run_through_the_end_of_next_month():
    assert plan_through(date(2026, 12, 13)) == date(2027, 1, 31)
    assert plan_through(date(2027, 1, 31)) == date(2027, 2, 28)


async def test_an_open_ended_contract_gets_this_and_next_months_fee(async_client: httpx.AsyncClient, fake_documents, db_session):
    start = TODAY.replace(day=1)
    contract = await accepted_contract(async_client, fake_documents, [
        {"seq": 1, "trigger_type": "recurring", "amount": {"amount": 40000, "currency": "INR"}},
    ], start=start)
    assert contract["end_date"] is None
    [schedule] = (await async_client.get(f"{BASE}/billing-schedules", params={"contract_id": contract["id"]})).json()
    lines = schedule["lines"]
    assert [amount(line["amount"]) for line in lines] == ["40000.00", "40000.00"]
    assert lines[0]["period_start"] == start.isoformat()
    assert lines[0]["billable"] is True and lines[1]["billable"] is False

    # As time passes the next months' lines are made, each month once.
    later = date(start.year + (start.month + 1) // 12, (start.month + 1) % 12 + 1, 5)  # two months on
    assert await extend_recurring_lines(db_session, later) == 2
    assert await extend_recurring_lines(db_session, later) == 0
    [schedule] = (await async_client.get(f"{BASE}/billing-schedules", params={"contract_id": contract["id"]})).json()
    assert len(schedule["lines"]) == 4
    assert len({line["period_start"] for line in schedule["lines"]}) == 4


async def test_a_recurring_term_needs_an_amount(async_client: httpx.AsyncClient):
    res = await async_client.post(f"{BASE}/contracts", json={
        "quotation_id": "00000000-0000-0000-0000-000000000000", "start_date": TODAY.isoformat(),
        "payment_terms": [{"seq": 1, "trigger_type": "recurring", "percent": 100}],
    })
    assert res.status_code == 422


# ------------------------------------------------------------------ B2: drafts on the billing day

async def _open_ended(client: httpx.AsyncClient, fake_documents) -> dict:
    return await accepted_contract(client, fake_documents, [
        {"seq": 1, "trigger_type": "recurring", "amount": {"amount": 40000, "currency": "INR"}},
    ], start=TODAY.replace(day=1))


async def test_the_fee_due_today_is_drafted_once(async_client: httpx.AsyncClient, fake_documents, fake_finance, db_session):
    import uuid
    from services.billing_schedule_service import draft_due_fees

    contract = await _open_ended(async_client, fake_documents)
    assert await draft_due_fees(db_session, TODAY) == 1
    assert await draft_due_fees(db_session, TODAY) == 0
    [schedule] = (await async_client.get(f"{BASE}/billing-schedules", params={"contract_id": contract["id"]})).json()
    this_month, next_month = schedule["lines"]
    assert this_month["status"] == "invoiced" and next_month["status"] == "planned"

    invoice = fake_finance.invoices[uuid.UUID(this_month["invoice_id"])]["response"]
    assert invoice["status"] == "draft"  # never issued by FBOS
    assert (invoice["service_period_start"], invoice["service_period_end"]) == (this_month["period_start"], this_month["period_end"])


async def test_a_company_can_turn_the_drafts_off(async_client: httpx.AsyncClient, fake_documents, db_session):
    from services.billing_schedule_service import draft_due_fees

    res = await async_client.patch(f"{BASE}/finance-settings", json={"recurring_fee_drafts": False}, headers={"If-Match": '"0"'})
    assert res.status_code == 200, res.json()
    assert res.json()["recurring_fee_drafts"] is False
    await _open_ended(async_client, fake_documents)
    assert await draft_due_fees(db_session, TODAY) == 0
