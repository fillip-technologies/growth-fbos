"""
Correcting and cancelling a contract before it is billed (sale → project plan, B3): dates, payment
terms and SLA tier are fixed while nothing is invoiced, an active contract's planned payments are
made again; a contract made by mistake is cancelled (never with a project or an invoice) and its
quotation can be made into a contract again.
"""
from datetime import timedelta
import uuid

import httpx
import pytest
from sqlalchemy import select

from exceptions import DeliveryServiceUnavailableError
from models.activity import Activity
from tests.test_finance_flow import BASE, TODAY, accepted_contract, key
from tests.test_retainer_changes_b7 import FEE
from tests.test_sales_flow import _act, _qualified_lead, _quotation
from tests.test_spend_fees_b4 import LAST_MONTH, THIS_MONTH, _lines

pytestmark = pytest.mark.asyncio

HALVES = [
    {"seq": 1, "trigger_type": "advance", "percent": 50},
    {"seq": 2, "trigger_type": "milestone", "milestone_code": "DESIGN", "percent": 50},
]
THIRDS = [
    {"seq": 1, "trigger_type": "advance", "percent": 30},
    {"seq": 2, "trigger_type": "milestone", "milestone_code": "DESIGN", "percent": 70},
]


async def _pending_contract(client: httpx.AsyncClient) -> dict:
    converted = await _qualified_lead(client)
    quote = await _quotation(client, converted["opportunity"]["id"])
    for action in ("submit", "send", "accept"):
        quote = (await _act(client, quote, action)).json()
    res = await client.post(
        f"{BASE}/contracts", json={"quotation_id": quote["id"], "start_date": TODAY.isoformat(), "payment_terms": HALVES}
    )
    assert res.status_code == 201, res.json()
    return res.json()


def _version(contract: dict) -> dict:
    return {"If-Match": f'"{contract["version"]}"'}


async def _correct(client: httpx.AsyncClient, contract: dict, body: dict) -> httpx.Response:
    return await client.patch(f"{BASE}/contracts/{contract['id']}", json=body, headers=_version(contract))


async def _cancel(client: httpx.AsyncClient, contract: dict, reason: str = "Made for the wrong customer") -> httpx.Response:
    return await client.post(f"{BASE}/contracts/{contract['id']}/cancel", json={"reason": reason}, headers=_version(contract))


async def _bill_first_line(client: httpx.AsyncClient, contract: dict) -> None:
    [first, *_] = await _lines(client, contract)
    billed = await client.post(f"{BASE}/billing-schedules/{first['schedule_id']}/lines/{first['id']}/invoices", headers=key())
    assert billed.status_code in (200, 201), billed.json()


# ------------------------------------------------------------------ correct


async def test_a_contract_awaiting_signature_is_corrected_with_history(async_client, db_session):
    contract = await _pending_contract(async_client)
    later = TODAY + timedelta(days=10)

    missing = await async_client.patch(f"{BASE}/contracts/{contract['id']}", json={"sla_tier": "gold"})
    assert missing.status_code == 428

    res = await _correct(async_client, contract, {
        "start_date": later.isoformat(), "end_date": (later + timedelta(days=90)).isoformat(),
        "payment_terms": THIRDS, "sla_tier": "gold",
    })
    assert res.status_code == 200, res.json()
    corrected = res.json()
    assert res.headers["ETag"] == f'"{contract["version"] + 1}"' == f'"{corrected["version"]}"'
    assert corrected["start_date"] == later.isoformat()
    assert [term["percent"] for term in corrected["payment_terms"]] == [30, 70]
    assert corrected["status"] == "pending_signature"

    notes = (await db_session.execute(
        select(Activity.summary).where(Activity.subject_id == uuid.UUID(contract["id"]), Activity.outcome == "corrected")
    )).scalars().all()
    assert len(notes) == 1
    assert f"start date {TODAY.isoformat()} → {later.isoformat()}" in notes[0]
    assert "payment terms 50% advance, 50% milestone DESIGN → 30% advance, 70% milestone DESIGN" in notes[0]
    assert "SLA tier none → gold" in notes[0]

    stale = await _correct(async_client, contract, {"sla_tier": "silver"})
    assert stale.status_code == 412
    assert stale.json()["detail"]["code"] == "VERSION_CONFLICT"


async def test_a_save_that_changes_nothing_changes_nothing(async_client, db_session):
    contract = await _pending_contract(async_client)
    res = await _correct(async_client, contract, {"start_date": TODAY.isoformat(), "payment_terms": HALVES})
    assert res.status_code == 200, res.json()
    assert res.json()["version"] == contract["version"]
    notes = (await db_session.execute(
        select(Activity.id).where(Activity.subject_id == uuid.UUID(contract["id"]), Activity.outcome == "corrected")
    )).scalars().all()
    assert notes == []


async def test_bad_corrections_are_refused(async_client):
    contract = await _pending_contract(async_client)
    short = [{"seq": 1, "trigger_type": "advance", "percent": 90}]
    res = await _correct(async_client, contract, {"payment_terms": short})
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "PAYMENT_TERMS_TOTAL_INVALID"

    backwards = await _correct(async_client, contract, {"end_date": (TODAY - timedelta(days=1)).isoformat()})
    assert backwards.status_code == 422
    assert backwards.json()["detail"]["code"] == "CONTRACT_DATES_INVALID"

    for body in ({}, {"start_date": None}, {"status": "active"}):
        assert (await _correct(async_client, contract, body)).status_code == 422, body


async def test_an_active_contracts_planned_payments_are_made_again(async_client, fake_documents):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    assert sorted(float(line["amount"]["amount"]) for line in await _lines(async_client, contract)) == [50000, 50000]

    res = await _correct(async_client, contract, {"payment_terms": THIRDS})
    assert res.status_code == 200, res.json()
    lines = await _lines(async_client, res.json())
    assert sorted((float(line["amount"]["amount"]), line["status"]) for line in lines) == [(30000, "planned"), (70000, "planned")]
    assert [line["seq"] for line in lines] == [1, 2]


async def test_a_skipped_month_stays_skipped_when_the_dates_are_corrected(async_client, fake_documents):
    contract = await accepted_contract(async_client, fake_documents, [FEE], start=LAST_MONTH)
    [this] = [line for line in await _lines(async_client, contract) if line["period_start"] == THIS_MONTH.isoformat()]
    skipped = await async_client.patch(
        f"{BASE}/billing-schedules/{this['schedule_id']}/lines/{this['id']}", json={"status": "cancelled"},
        headers={"If-Match": f'"{this["version"]}"'},
    )
    assert skipped.status_code == 200, skipped.json()

    res = await _correct(async_client, contract, {"start_date": LAST_MONTH.replace(day=15).isoformat()})
    assert res.status_code == 200, res.json()
    lines = await _lines(async_client, res.json())
    this_month = [line["status"] for line in lines if line["period_start"] == THIS_MONTH.isoformat()]
    assert this_month == ["cancelled"]
    [first] = [line for line in lines if line["period_start"] == LAST_MONTH.replace(day=15).isoformat()]
    assert first["status"] == "planned" and float(first["amount"]["amount"]) < 30000  # the part month


async def test_no_correction_while_a_payment_is_ready_to_bill(async_client, fake_documents):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    [first, *_] = await _lines(async_client, contract)
    ready = await async_client.patch(
        f"{BASE}/billing-schedules/{first['schedule_id']}/lines/{first['id']}", json={"status": "ready"},
        headers={"If-Match": f'"{first["version"]}"'},
    )
    assert ready.status_code == 200, ready.json()

    res = await _correct(async_client, contract, {"payment_terms": THIRDS})
    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "CONTRACT_PAYMENT_READY"
    assert res.json()["detail"]["meta"]["line_ids"] == [first["id"]]

    # The SLA tier doesn't move a payment.
    assert (await _correct(async_client, contract, {"sla_tier": "gold"})).status_code == 200


async def test_an_invoiced_contract_is_neither_corrected_nor_cancelled(async_client, fake_documents):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    await _bill_first_line(async_client, contract)

    res = await _correct(async_client, contract, {"payment_terms": THIRDS})
    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "CONTRACT_ALREADY_BILLED"
    assert res.json()["detail"]["meta"]["invoice_id"]

    cancel = await _cancel(async_client, contract)
    assert cancel.status_code == 409
    assert cancel.json()["detail"]["code"] == "CONTRACT_ALREADY_BILLED"


# ------------------------------------------------------------------ cancel


async def test_cancelling_frees_the_quotation(async_client, fake_documents):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    again = {"quotation_id": contract["accepted_quotation_id"], "start_date": TODAY.isoformat(), "payment_terms": HALVES}

    second = await async_client.post(f"{BASE}/contracts", json=again)
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "QUOTATION_HAS_CONTRACT"
    assert second.json()["detail"]["meta"]["contract_id"] == contract["id"]

    assert (await async_client.post(f"{BASE}/contracts/{contract['id']}/cancel", json={"reason": " "},
                                    headers=_version(contract))).status_code == 422
    res = await _cancel(async_client, contract, "  Signed with the wrong entity  ")
    assert res.status_code == 200, res.json()
    cancelled = res.json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["end_reason"] == "Signed with the wrong entity"
    assert {line["status"] for line in await _lines(async_client, cancelled)} == {"cancelled"}

    listed = (await async_client.get(f"{BASE}/contracts", params={"status": "cancelled"})).json()["data"]
    assert [item["id"] for item in listed] == [contract["id"]]

    redo = await async_client.post(f"{BASE}/contracts", json=again)
    assert redo.status_code == 201, redo.json()

    for refused in (await _correct(async_client, cancelled, {"sla_tier": "gold"}), await _cancel(async_client, cancelled)):
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "INVALID_STATE_TRANSITION"


async def test_a_contract_awaiting_signature_can_be_cancelled(async_client):
    contract = await _pending_contract(async_client)
    res = await _cancel(async_client, contract)
    assert res.status_code == 200, res.json()
    assert res.json()["status"] == "cancelled"


async def test_no_cancel_while_a_project_is_linked(async_client, fake_documents, fake_delivery):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    project_id = uuid.uuid4()
    fake_delivery.contract_projects[uuid.UUID(contract["id"])] = [project_id]

    res = await _cancel(async_client, contract)
    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "CONTRACT_HAS_PROJECT"
    assert res.json()["detail"]["meta"]["work_unit_id"] == str(project_id)


async def test_no_cancel_when_projects_cant_be_checked(async_client, fake_documents, fake_delivery):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    fake_delivery.refusal = DeliveryServiceUnavailableError()

    res = await _cancel(async_client, contract)
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "DELIVERY_SERVICE_UNAVAILABLE"
    assert "wasn't cancelled" in res.json()["detail"]["message"]
    assert (await async_client.get(f"{BASE}/contracts/{contract['id']}")).json()["status"] == "active"


async def test_a_cancelled_retainer_stops_its_yearly_review(async_client, fake_documents, fake_delivery):
    contract = await accepted_contract(async_client, fake_documents, [FEE])
    res = await _cancel(async_client, contract)
    assert res.status_code == 200, res.json()
    assert fake_delivery.recurring_syncs[-1]["target_status"] == "ended"
    assert fake_delivery.recurring_syncs[-1]["subject_id"] == uuid.UUID(contract["id"])
