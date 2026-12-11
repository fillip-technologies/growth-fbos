"""
POST /leads/assignments gives several unclaimed leads to one person, all or nothing; GET /leads?page=
pages by number with a total.
"""

import uuid
from datetime import datetime

import pytest

from models.lead import Lead
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_lead_ownership import ASHA, SALES_MANAGER, SALES_REP, VIK, _events, _if_match, _lead, act_as
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio


async def _assign(client, lead_ids, to_user_id=ASHA, **fields):
    return await client.post(
        f"{BASE}/leads/assignments", json={"lead_ids": [str(i) for i in lead_ids], "to_user_id": str(to_user_id)} | fields
    )


async def test_a_manager_assigns_several_unclaimed_leads_at_once(async_client):
    first, second = await _lead(async_client), await _lead(async_client, contact_name="Meena")

    act_as(TEST_USER_ID, SALES_MANAGER)
    res = await _assign(async_client, [first["id"], second["id"]], reason="Bihar leads")

    assert res.status_code == 200, res.text
    assigned = res.json()["assigned"]
    assert [lead["id"] for lead in assigned] == [first["id"], second["id"]]
    assert all(lead["owner"]["id"] == str(ASHA) for lead in assigned)
    assert all(lead["version"] == first["version"] + 1 for lead in assigned)
    event = (await _events(async_client, first["id"]))[-1]
    assert (event["event"], event["from_user_id"], event["to_user_id"], event["note"]) == (
        "transferred", None, str(ASHA), "Bihar leads"
    )
    mine = (await async_client.get(f"{BASE}/leads", params={"owner_user_id": str(ASHA)})).json()["data"]
    assert {lead["id"] for lead in mine} == {first["id"], second["id"]}


async def test_assigning_in_bulk_needs_assign(async_client):
    lead = await _lead(async_client)

    act_as(VIK, SALES_REP)
    res = await _assign(async_client, [lead["id"]])

    assert res.status_code == 403
    assert res.json()["detail"]["meta"]["required_permission"] == "revenue.lead.assign"


async def test_nothing_changes_when_one_lead_is_already_taken(async_client):
    free = await _lead(async_client)
    taken = await _lead(async_client, owner_user_id=str(TEST_USER_ID))
    missing = uuid.uuid4()

    act_as(TEST_USER_ID, SALES_MANAGER)
    res = await _assign(async_client, [free["id"], taken["id"], missing])

    assert res.status_code == 409
    detail = res.json()["detail"]
    assert detail["code"] == "LEADS_NOT_ASSIGNABLE"
    assert [(row["id"], row["reason"]) for row in detail["meta"]["leads"]] == [
        (taken["id"], "already_assigned"), (str(missing), "not_found")
    ]
    still_free = (await async_client.get(f"{BASE}/leads/{free['id']}")).json()
    assert still_free["owner"] is None
    assert still_free["version"] == free["version"]


async def test_a_closed_lead_is_not_assigned(async_client):
    lead = await _lead(async_client)
    res = await async_client.post(
        f"{BASE}/leads/{lead['id']}/disqualify", json={"reason": "duplicate"}, headers=_if_match(lead)
    )
    assert res.status_code == 200, res.text

    act_as(TEST_USER_ID, SALES_MANAGER)
    res = await _assign(async_client, [lead["id"]])

    assert res.status_code == 409
    assert res.json()["detail"]["meta"]["leads"][0]["reason"] == "closed"


async def test_leads_in_bulk_go_only_to_people_who_may_take_them(async_client, fake_identity):
    fake_identity.allowed = {ASHA: "Asha"}
    lead = await _lead(async_client)

    act_as(TEST_USER_ID, SALES_MANAGER)
    res = await _assign(async_client, [lead["id"]], to_user_id=VIK)

    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "LEAD_ASSIGNEE_NOT_ALLOWED"


async def test_another_organizations_lead_is_not_found(async_client, db_session):
    other = Lead(organization_id=uuid.uuid4(), name="LD-X", contact_name="X", status="new")
    db_session.add(other)
    await db_session.commit()

    act_as(TEST_USER_ID, SALES_MANAGER)
    res = await _assign(async_client, [other.id])

    assert res.status_code == 409
    assert res.json()["detail"]["meta"]["leads"][0]["reason"] == "not_found"


async def test_the_list_pages_by_number_with_a_total(async_client, db_session):
    for day in range(1, 6):
        db_session.add(
            Lead(organization_id=TEST_ORG_ID, name=f"LD-{day}", contact_name=f"L{day}", status="new",
                 created_at=datetime(2026, 11, day, 9, 0))
        )
    db_session.add(
        Lead(organization_id=TEST_ORG_ID, name="LD-9", contact_name="Taken", status="new", owner_user_id=TEST_USER_ID,
             created_at=datetime(2026, 11, 9, 9, 0))
    )
    await db_session.commit()

    async def page(n, **params):
        return (await async_client.get(f"{BASE}/leads", params={"limit": 2, "page": n} | params)).json()

    first, last = await page(1), await page(3)
    assert [lead["code"] for lead in first["data"]] == ["LD-9", "LD-5"]
    assert (first["page"]["total"], first["page"]["page"], first["page"]["has_more"]) == (6, 1, True)
    assert [lead["code"] for lead in last["data"]] == ["LD-2", "LD-1"]
    assert last["page"]["has_more"] is False

    unclaimed = await page(1, unclaimed=True)
    assert unclaimed["page"]["total"] == 5

    cursor_paged = (await async_client.get(f"{BASE}/leads", params={"limit": 2})).json()
    assert cursor_paged["page"]["total"] is None
