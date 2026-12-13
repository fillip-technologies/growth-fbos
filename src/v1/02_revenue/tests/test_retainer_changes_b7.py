"""
Changing and ending a retainer (retainer plan B7): a fee changed from a date rebuilds only the
lines from then on; a skipped month stays skipped; "End retainer" uses the notice it was sold with,
trims the schedule and tells Delivery; a running retainer gets its yearly review task.
"""
from datetime import date, timedelta
import uuid

import httpx
import pytest
from sqlalchemy import update

from models.contract import Contract
from models.quotation import QuotationItem
from tests.test_finance_flow import BASE, TODAY, accepted_contract
from tests.test_spend_fees_b4 import LAST_MONTH, THIS_MONTH, _lines

pytestmark = pytest.mark.asyncio

NEXT_MONTH = (THIS_MONTH + timedelta(days=32)).replace(day=1)
FEE = {"seq": 1, "trigger_type": "recurring", "amount": {"amount": 30000, "currency": "INR"}}


async def _retainer(client: httpx.AsyncClient, fake_documents) -> dict:
    return await accepted_contract(client, fake_documents, [FEE], start=LAST_MONTH)


def _by_period(lines: list[dict]) -> dict:
    return {(line["period_start"], line["status"]): float(line["amount"]["amount"]) for line in lines if line.get("period_start")}


async def test_a_fee_change_rebuilds_only_the_months_from_its_date(async_client, fake_documents):
    contract = await _retainer(async_client, fake_documents)
    lines = await _lines(async_client, contract)
    # Last month is invoiced: a change from then is refused.
    [last] = [line for line in lines if line["period_start"] == LAST_MONTH.isoformat()]
    billed = await async_client.post(f"{BASE}/billing-schedules/{last['schedule_id']}/lines/{last['id']}/invoices", headers={"Idempotency-Key": str(uuid.uuid4())})
    assert billed.status_code in (200, 201), billed.json()
    contract = (await async_client.get(f"{BASE}/contracts/{contract['id']}")).json()

    change = {"payment_term_seq": 1, "effective_from": LAST_MONTH.replace(day=15).isoformat(),
              "amount": {"amount": 45000, "currency": "INR"}}
    refused = await async_client.post(f"{BASE}/contracts/{contract['id']}/fee-changes", json=change,
                                      headers={"If-Match": f'"{contract["version"]}"'})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "FEE_ALREADY_BILLED"

    change["effective_from"] = NEXT_MONTH.isoformat()
    res = await async_client.post(f"{BASE}/contracts/{contract['id']}/fee-changes", json=change,
                                  headers={"If-Match": f'"{contract["version"]}"'})
    assert res.status_code == 201, res.json()
    terms = res.json()["payment_terms"]
    assert terms[0]["end_date"] == (NEXT_MONTH - timedelta(days=1)).isoformat()
    assert terms[1]["start_date"] == NEXT_MONTH.isoformat() and float(terms[1]["amount"]["amount"]) == 45000

    periods = _by_period(await _lines(async_client, res.json()))
    assert periods[(LAST_MONTH.isoformat(), "invoiced")] == 30000  # billed stays billed
    assert periods[(THIS_MONTH.isoformat(), "planned")] == 30000
    assert periods[(NEXT_MONTH.isoformat(), "planned")] == 45000

    stale = await async_client.post(f"{BASE}/contracts/{contract['id']}/fee-changes", json=change,
                                    headers={"If-Match": f'"{contract["version"]}"'})
    assert stale.status_code == 412


async def test_a_skipped_month_stays_skipped_when_the_fee_changes(async_client, fake_documents):
    contract = await _retainer(async_client, fake_documents)
    [this] = [line for line in await _lines(async_client, contract) if line["period_start"] == THIS_MONTH.isoformat()]
    skipped = await async_client.patch(f"{BASE}/billing-schedules/{this['schedule_id']}/lines/{this['id']}", json={"status": "cancelled"},
                                         headers={"If-Match": f'"{this["version"]}"'})
    assert skipped.status_code == 200, skipped.json()

    change = {"payment_term_seq": 1, "effective_from": THIS_MONTH.isoformat(), "amount": {"amount": 10000, "currency": "INR"}}
    res = await async_client.post(f"{BASE}/contracts/{contract['id']}/fee-changes", json=change,
                                  headers={"If-Match": f'"{contract["version"]}"'})
    assert res.status_code == 201, res.json()
    statuses = {line["status"] for line in await _lines(async_client, res.json()) if line["period_start"] == THIS_MONTH.isoformat()}
    assert statuses == {"cancelled"}


async def test_ending_a_retainer_uses_its_notice_and_trims_the_schedule(async_client, fake_documents, fake_delivery, db_session):
    contract = await _retainer(async_client, fake_documents)
    # The yearly review task was set up when it went live.
    review = [s for s in getattr(fake_delivery, "recurring_syncs", []) if s["subject_type"] == "revenue.contract"]
    assert review and review[-1]["items"][0]["code"] == "retainer_review"
    assert review[-1]["items"][0]["rrule"].startswith(f"FREQ=YEARLY;BYMONTH={LAST_MONTH.month};")

    row = await db_session.get(Contract, uuid.UUID(contract["id"]))
    await db_session.execute(
        update(QuotationItem).where(QuotationItem.quotation_id == row.accepted_quotation_id).values(terms={"notice_days": 30})
    )
    await db_session.commit()

    preview = (await async_client.get(f"{BASE}/contracts/{contract['id']}/ending")).json()
    assert preview["notice_days"] == 30
    assert preview["suggested_end_date"] == (TODAY + timedelta(days=30)).isoformat()

    no_reason = await async_client.put(f"{BASE}/contracts/{contract['id']}/ending", json={},
                                       headers={"If-Match": f'"{contract["version"]}"'})
    assert no_reason.status_code == 422

    res = await async_client.put(f"{BASE}/contracts/{contract['id']}/ending", json={"reason": "Budget cut"},
                                 headers={"If-Match": f'"{contract["version"]}"'})
    assert res.status_code == 200, res.json()
    body = res.json()
    end = TODAY + timedelta(days=30)
    assert body["end_date"] == end.isoformat() and body["delivery"] == "done"
    assert body["contract"]["end_date"] == end.isoformat() and body["contract"]["notice_given_on"] == TODAY.isoformat()
    assert fake_delivery.work_ends[-1]["end_date"] == end
    lines = [line for line in await _lines(async_client, body["contract"]) if line["status"] != "cancelled"]
    assert lines and all(line["period_end"] <= end.isoformat() for line in lines)
    assert max(line["period_end"] for line in lines) == end.isoformat()  # the last part month, cut to its days

    # Sent again with the same date (e.g. after Delivery failed): nothing else changes.
    again = await async_client.put(f"{BASE}/contracts/{contract['id']}/ending",
                                   json={"reason": "Budget cut", "end_date": end.isoformat()},
                                   headers={"If-Match": f'"{body["contract"]["version"]}"'})
    assert again.status_code == 200 and again.json()["contract"]["version"] == body["contract"]["version"]


async def test_ending_without_a_notice_period_needs_a_date(async_client, fake_documents, fake_delivery):
    contract = await _retainer(async_client, fake_documents)
    res = await async_client.put(f"{BASE}/contracts/{contract['id']}/ending", json={"reason": "Moving on"},
                                 headers={"If-Match": f'"{contract["version"]}"'})
    assert res.status_code == 422 and res.json()["detail"]["code"] == "END_DATE_REQUIRED"

    from exceptions import DeliveryServiceUnavailableError
    fake_delivery.refusal = DeliveryServiceUnavailableError()
    end = TODAY + timedelta(days=3)
    res = await async_client.put(f"{BASE}/contracts/{contract['id']}/ending",
                                 json={"reason": "Moving on", "end_date": end.isoformat()},
                                 headers={"If-Match": f'"{contract["version"]}"'})
    assert res.status_code == 200, res.json()
    assert res.json()["delivery"] == "failed"


async def test_a_contract_shows_what_each_month_includes(async_client, fake_documents, db_session):
    contract = await _retainer(async_client, fake_documents)
    row = await db_session.get(Contract, uuid.UUID(contract["id"]))
    terms = {"inclusions": [{"label": "Instagram posts", "quantity": 12, "task_key": "posts"}, {"label": "Monthly report"}]}
    await db_session.execute(update(QuotationItem).where(QuotationItem.quotation_id == row.accepted_quotation_id).values(terms=terms))
    await db_session.commit()

    read = (await async_client.get(f"{BASE}/contracts/{contract['id']}")).json()
    assert [(i["label"], i["quantity"], i["task_key"]) for i in read["inclusions"]] == [
        ("Instagram posts", 12, "posts"), ("Monthly report", None, None),
    ]


async def test_a_finished_retainer_closes_once_nothing_is_left_to_bill(async_client, fake_documents, db_session):
    from services.contract_lifecycle import close_finished_retainers

    contract = await _retainer(async_client, fake_documents)
    end = TODAY + timedelta(days=3)
    ended = await async_client.put(f"{BASE}/contracts/{contract['id']}/ending", json={"reason": "Done", "end_date": end.isoformat()},
                                   headers={"If-Match": f'"{contract["version"]}"'})
    assert ended.status_code == 200, ended.json()
    after_end = end + timedelta(days=1)

    # Lines are still planned: it stays running so they are billed.
    assert await close_finished_retainers(db_session, after_end) == 0
    for line in await _lines(async_client, ended.json()["contract"]):
        if line["status"] == "planned":
            res = await async_client.patch(f"{BASE}/billing-schedules/{line['schedule_id']}/lines/{line['id']}",
                                           json={"status": "cancelled"}, headers={"If-Match": f'"{line["version"]}"'})
            assert res.status_code == 200, res.json()

    assert await close_finished_retainers(db_session, end) == 0  # not over yet
    assert await close_finished_retainers(db_session, after_end) == 1
    await db_session.commit()
    read = (await async_client.get(f"{BASE}/contracts/{contract['id']}")).json()
    assert read["status"] == "terminated"  # ended with notice
