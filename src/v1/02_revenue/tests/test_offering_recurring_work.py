"""S-2: an offering's repeating work, and the internal read Delivery makes project rules from."""

from datetime import date
import uuid

import httpx
import pytest

from config import settings
from models.client import Client
from models.contract import Contract, ContractTerm
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"
UNIT = str(uuid.uuid4())


def _item(code: str = "monthly-posts", **over) -> dict:
    return {
        "code": code,
        "title": "Monthly social posts",
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=1",
        "due_in_days": 3,
        "assignee_rule": {"type": "unit_head", "unit_id": UNIT},
        **over,
    }


async def _offering(async_client: httpx.AsyncClient, **over) -> httpx.Response:
    body = {
        "code": f"SMM-{uuid.uuid4().hex[:6]}",
        "name": "SMM Monthly",
        "vertical_id": str(uuid.uuid4()),
        "list_price": {"amount": 20000.0, "currency": "INR"},
        **over,
    }
    return await async_client.post(f"{BASE}/offerings", json=body)


async def test_create_read_and_update(async_client):
    res = await _offering(async_client, recurring_work={"items": [_item()]})
    assert res.status_code == 201, res.json()
    created = res.json()
    assert created["recurring_work"]["items"][0]["code"] == "monthly-posts"
    assert created["recurring_work"]["items"][0]["assignee_rule"] == {"type": "unit_head", "unit_id": UNIT}

    read = (await async_client.get(f"{BASE}/offerings/{created['id']}")).json()
    assert read["recurring_work"] == created["recurring_work"]

    # Left out: kept.
    res = await async_client.patch(f"{BASE}/offerings/{created['id']}", json={"sac_code": "998361"})
    assert res.status_code == 200, res.json()
    assert res.json()["recurring_work"]["items"][0]["title"] == "Monthly social posts"

    # Replaced.
    res = await async_client.patch(
        f"{BASE}/offerings/{created['id']}",
        json={"recurring_work": {"items": [_item("weekly-report", rrule="FREQ=WEEKLY;BYDAY=MO", assignee_rule={"type": "record_owner"})]}},
    )
    assert [i["code"] for i in res.json()["recurring_work"]["items"]] == ["weekly-report"]

    # Null clears; so do no items.
    res = await async_client.patch(f"{BASE}/offerings/{created['id']}", json={"recurring_work": None})
    assert res.json()["recurring_work"] is None
    plain = (await _offering(async_client, recurring_work={"items": []})).json()
    assert plain["recurring_work"] is None


@pytest.mark.parametrize(
    "items",
    [
        [_item(code="Bad Code")],
        [_item(), _item()],
        [_item(rrule="RRULE:FREQ=DAILY")],
        [_item(assignee_rule={"type": "manager_of", "user": "creator"})],
        [_item(assignee_rule={"type": "unit_head"})],
        [_item(assignee_rule={"type": "position", "position_id": "not-a-uuid"})],
        [_item(due_in_days=31)],
        [_item(code=f"item-{n}") for n in range(21)],
    ],
)
async def test_bad_recurring_work_is_refused(async_client, items):
    assert (await _offering(async_client, recurring_work={"items": items})).status_code == 422


async def _contract(db_session, offerings: list[str], org_id=TEST_ORG_ID) -> Contract:
    client = Client(
        organization_id=org_id, code=f"CLI-{uuid.uuid4().hex[:6]}", name="Apex", client_type="direct",
        owner_user_id=uuid.uuid4(),
    )
    db_session.add(client)
    await db_session.flush()
    contract = Contract(
        organization_id=org_id, client_id=client.id, contract_no=f"CON-{uuid.uuid4().hex[:6]}",
        contract_type="retainer", status="active", start_date=date(2026, 12, 1), end_date=date(2027, 11, 30),
    )
    db_session.add(contract)
    await db_session.flush()
    for offering_id in offerings:
        db_session.add(
            ContractTerm(contract_id=contract.id, offering_id=uuid.UUID(offering_id), unit_price=20000, billing_model="recurring")
        )
    await db_session.commit()
    return contract


async def test_internal_read_lists_only_lines_with_repeating_work(async_client, db_session, monkeypatch):
    with_work = (await _offering(async_client, recurring_work={"items": [_item()]})).json()
    without = (await _offering(async_client)).json()
    contract = await _contract(db_session, [with_work["id"], without["id"]])
    path = f"{BASE}/internal/contracts/{contract.id}/recurring-work"

    res = await async_client.get(path, params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 200, res.json()
    body = res.json()
    assert (body["status"], body["start_date"], body["end_date"]) == ("active", "2026-12-01", "2027-11-30")
    assert [(line["offering_id"], line["offering_name"]) for line in body["lines"]] == [(with_work["id"], "SMM Monthly")]
    assert body["lines"][0]["items"][0]["rrule"] == "FREQ=MONTHLY;BYMONTHDAY=1"

    plain = await _contract(db_session, [without["id"]])
    res = await async_client.get(f"{BASE}/internal/contracts/{plain.id}/recurring-work", params={"organization_id": str(TEST_ORG_ID)})
    assert res.json()["lines"] == []

    # Another organization's contract is not found.
    res = await async_client.get(path, params={"organization_id": str(uuid.uuid4())})
    assert res.status_code == 404

    # Refused without the internal token.
    monkeypatch.setattr(settings, "internal_service_token", "tok-1")
    assert (await async_client.get(path, params={"organization_id": str(TEST_ORG_ID)})).status_code == 403
    res = await async_client.get(
        path, params={"organization_id": str(TEST_ORG_ID)}, headers={"X-FBOS-Internal-Token": "tok-1"}
    )
    assert res.status_code == 200
