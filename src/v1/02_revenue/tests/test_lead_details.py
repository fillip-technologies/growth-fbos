"""
Correcting a lead's details (sale → project plan, B5): the contact, company, business line and
source, by whoever handles the lead or a sales manager, until it is qualified; each correction is
one `details_changed` event with the old and new values.
"""

import uuid

import pytest
from sqlalchemy import update

from models.lead import Lead
from tests.conftest import TEST_USER_ID
from tests.test_lead_ownership import ASHA, SALES_MANAGER, VIK, _events, _if_match, _lead, act_as
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio


async def _patch(client, lead: dict, body: dict):
    return await client.patch(f"{BASE}/leads/{lead['id']}", json=body, headers=_if_match(lead))


async def test_the_owner_corrects_the_details_and_the_history_shows_old_and_new(async_client):
    old_vertical, vertical = uuid.uuid4(), uuid.uuid4()
    lead = await _lead(
        async_client, owner_user_id=str(ASHA), vertical_id=str(old_vertical), contact_phone="98765", contact_email="ravi@exmaple.com"
    )
    act_as(ASHA)

    res = await _patch(
        async_client,
        lead,
        {
            "contact_name": "  Ravi Kumar ",
            "contact_phone": "9876543210",
            "contact_email": "ravi@example.com",
            "company_name": "Ravi Traders",
            "vertical_id": str(vertical),
            "source": "referral",
        },
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["contact_name"], body["contact_phone"], body["contact_email"], body["company_name"], body["source"]) == (
        "Ravi Kumar", "9876543210", "ravi@example.com", "Ravi Traders", "referral",
    )
    assert body["version"] == lead["version"] + 1
    assert res.headers["ETag"] == f'"{body["version"]}"'
    events = await _events(async_client, lead["id"])
    assert [e["event"] for e in events] == ["created", "details_changed"]
    changed = events[-1]
    assert changed["actor_user_id"] == str(ASHA)
    assert changed["changes"] == {
        "contact_name": {"from": "Ravi", "to": "Ravi Kumar"},
        "contact_phone": {"from": "98765", "to": "9876543210"},
        "contact_email": {"from": "ravi@exmaple.com", "to": "ravi@example.com"},
        "company_name": {"from": None, "to": "Ravi Traders"},
        "vertical_id": {"from": str(old_vertical), "to": str(vertical)},
        "source": {"from": "website", "to": "referral"},
    }
    assert events[0]["changes"] is None


async def test_clearing_an_optional_detail_and_blank_text_count_as_none(async_client):
    lead = await _lead(async_client, contact_phone="98765", company_name="Old Co")

    res = await _patch(async_client, lead, {"contact_phone": None, "company_name": "   "})

    assert res.status_code == 200, res.text
    assert (res.json()["contact_phone"], res.json()["company_name"]) == (None, None)
    changed = (await _events(async_client, lead["id"]))[-1]
    assert changed["changes"] == {"contact_phone": {"from": "98765", "to": None}, "company_name": {"from": "Old Co", "to": None}}


async def test_a_save_that_changes_no_detail_writes_no_event(async_client):
    lead = await _lead(async_client, contact_phone="98765")

    res = await _patch(async_client, lead, {"contact_name": "Ravi", "contact_phone": "98765", "score": 40})

    assert res.status_code == 200, res.text
    assert [e["event"] for e in await _events(async_client, lead["id"])] == ["created"]


async def test_someone_else_may_not_correct_a_claimed_lead_but_a_manager_may(async_client):
    lead = await _lead(async_client, owner_user_id=str(ASHA))

    act_as(VIK)
    refused = await _patch(async_client, lead, {"contact_phone": "111"})
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "NOT_LEAD_OWNER"

    act_as(VIK, SALES_MANAGER)
    res = await _patch(async_client, lead, {"contact_phone": "111"})
    assert res.status_code == 200, res.text
    assert (await _events(async_client, lead["id"]))[-1]["actor_user_id"] == str(VIK)


async def test_an_unclaimed_lead_is_corrected_by_anyone_who_may_work_leads(async_client):
    lead = await _lead(async_client)
    act_as(VIK)
    res = await _patch(async_client, lead, {"company_name": "Ravi Traders"})
    assert res.status_code == 200, res.text


@pytest.mark.parametrize("status", ["qualified", "converted"])
async def test_a_qualified_or_converted_lead_keeps_its_details(async_client, db_session, status):
    lead = await _lead(async_client, owner_user_id=str(TEST_USER_ID), contact_phone="98765")
    await db_session.execute(update(Lead).where(Lead.id == uuid.UUID(lead["id"])).values(status=status))
    await db_session.commit()

    res = await _patch(async_client, lead, {"contact_phone": "111"})

    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "LEAD_DETAILS_FROZEN"
    assert res.json()["detail"]["meta"] == {"status": status}
    assert (await async_client.get(f"{BASE}/leads/{lead['id']}")).json()["contact_phone"] == "98765"
    # Its score and custom fields can still be set.
    assert (await _patch(async_client, lead, {"score": 70})).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"contact_name": None},
        {"contact_name": "  "},
        {"source": None},
        {"source": "billboard"},
        {"contact_phone": "9" * 51},
        {"contact_email": "a" * 256},
        {"company_name": "c" * 256},
        {"status": "qualified"},
        {"owner_user_id": str(uuid.uuid4())},
    ],
)
async def test_details_have_the_same_limits_as_a_new_lead(async_client, body):
    lead = await _lead(async_client)
    res = await _patch(async_client, lead, body)
    assert res.status_code == 422, res.text


async def test_a_stale_version_is_refused(async_client):
    lead = await _lead(async_client)
    assert (await _patch(async_client, lead, {"contact_phone": "1"})).status_code == 200
    stale = await _patch(async_client, lead, {"contact_phone": "2"})
    assert stale.status_code == 412
    assert stale.json()["detail"]["code"] == "VERSION_CONFLICT"
