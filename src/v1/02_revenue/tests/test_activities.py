"""Tests for timeline activity ordering, subject validation, customer subject, meeting links, and history."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest

from models.activity import Activity
from models.client import Client
from models.lead import Lead
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_sales_flow import BASE, CONSENT

pytestmark = pytest.mark.asyncio


async def test_list_activities_returns_150_entries_newest_first_with_keyset_cursor(async_client, db_session):
    lead = Lead(
        organization_id=TEST_ORG_ID,
        vertical_id=uuid.uuid4(),
        name="Cursor Test Lead",
        contact_name="Cursor Prospect",
        owner_user_id=TEST_USER_ID,
        status="new",
    )
    db_session.add(lead)
    await db_session.flush()

    t0 = datetime(2026, 1, 1, 0, 0, 0)
    # Mix some identical timestamps too so id DESC tie-breaking is exercised across pages.
    for idx in range(150):
        offset_minutes = idx // 2 if idx < 6 else idx
        db_session.add(
            Activity(
                organization_id=TEST_ORG_ID,
                subject_type="commercial.lead",
                subject_id=lead.id,
                activity_type="call",
                owner_user_id=TEST_USER_ID,
                occurred_at=t0 + timedelta(minutes=offset_minutes),
                summary=f"Call #{idx}",
            )
        )
    await db_session.commit()

    page1_res = await async_client.get(f"{BASE}/activities", params={"subject_id": str(lead.id), "limit": 100})
    assert page1_res.status_code == 200, page1_res.text
    page1 = page1_res.json()
    assert len(page1["data"]) == 100
    assert page1["page"]["has_more"] is True
    assert page1["page"]["next_cursor"]

    page2_res = await async_client.get(
        f"{BASE}/activities",
        params={"subject_id": str(lead.id), "limit": 100, "cursor": page1["page"]["next_cursor"]},
    )
    assert page2_res.status_code == 200, page2_res.text
    page2 = page2_res.json()
    assert len(page2["data"]) == 50
    assert page2["page"]["has_more"] is False

    combined = page1["data"] + page2["data"]
    assert len({row["id"] for row in combined}) == 150
    sort_keys = [(row["occurred_at"], row["id"]) for row in combined]
    assert sort_keys == sorted(sort_keys, reverse=True)
    # First entry on page 1 is strictly the newest one (#149), and last on page 2 is from the earliest pair.
    assert page1["data"][0]["summary"] == "Call #149"


async def test_log_activity_rejects_other_org_lead_and_unsupported_subject_before_delivery(
    async_client, db_session, fake_delivery
):
    other_lead = Lead(
        organization_id=uuid.uuid4(),
        vertical_id=uuid.uuid4(),
        name="Other Org Lead",
        contact_name="Stranger",
        owner_user_id=uuid.uuid4(),
        status="new",
    )
    db_session.add(other_lead)
    await db_session.commit()

    bad_org = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.lead", "id": str(other_lead.id)},
            "activity_type": "call",
            "occurred_at": datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc).isoformat(),
            "summary": "Should not log",
        },
    )
    assert bad_org.status_code == 404
    assert bad_org.json()["detail"]["code"] == "LEAD_NOT_FOUND"
    assert fake_delivery.recorded == []

    bad_type = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.banana", "id": str(uuid.uuid4())},
            "activity_type": "call",
            "occurred_at": datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc).isoformat(),
            "summary": "Unknown type",
        },
    )
    assert bad_type.status_code == 422
    assert bad_type.json()["detail"]["code"] == "SUBJECT_TYPE_UNSUPPORTED"
    assert fake_delivery.recorded == []

    own_lead = await async_client.post(
        f"{BASE}/leads",
        json={"vertical_id": str(uuid.uuid4()), "contact_name": "Valid Lead", "consent": CONSENT},
    )
    assert own_lead.status_code == 201
    ok_rev = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "revenue.lead", "id": own_lead.json()["id"]},
            "activity_type": "note",
            "occurred_at": datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc).isoformat(),
            "summary": "Normalized from revenue.lead",
        },
    )
    assert ok_rev.status_code == 201, ok_rev.text
    assert ok_rev.json()["subject"]["type"] == "commercial.lead"


async def test_log_activity_on_customer_validates_client_and_records_delivery_task(
    async_client, db_session, fake_delivery
):
    missing_res = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.client", "id": str(uuid.uuid4())},
            "activity_type": "call",
            "occurred_at": datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).isoformat(),
            "summary": "Unknown customer call",
        },
    )
    assert missing_res.status_code == 404
    assert missing_res.json()["detail"]["code"] == "CLIENT_NOT_FOUND"
    assert fake_delivery.recorded == []

    customer = Client(
        organization_id=TEST_ORG_ID,
        code="CL-HIST-1",
        name="Acme Customer",
        client_type="company",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(customer)
    await db_session.commit()

    res = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.client", "id": str(customer.id)},
            "activity_type": "call",
            "occurred_at": datetime(2026, 12, 2, 10, 30, tzinfo=timezone.utc).isoformat(),
            "summary": "Quarterly check-in with Acme",
            "task": {"mode": "record"},
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    [asked] = fake_delivery.recorded
    assert (asked["subject"].type, asked["subject"].id) == ("revenue.client", customer.id)
    assert body["subject"]["type"] == "commercial.client"
    assert body["task"]["status"] == "done"
    assert body["source"] == {"type": "task.task", "id": body["task"]["id"]}

