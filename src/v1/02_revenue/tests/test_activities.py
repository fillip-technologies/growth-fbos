"""Tests for timeline activity ordering, subject validation, customer subject, meeting links, and history."""

from datetime import date, datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select

from models.activity import Activity
from models.client import Client
from models.contract import Contract
from models.lead import Lead
from models.opportunity import Opportunity
from models.outbox import Outbox
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_sales_flow import ADDRESS, BASE, CONSENT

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


async def test_unified_history_across_lead_opportunity_contract_and_customer(async_client, db_session):
    lead_res = await async_client.post(
        f"{BASE}/leads",
        json={
            "vertical_id": str(uuid.uuid4()),
            "contact_name": "Priya Nair",
            "company_name": "Nile Works",
            "consent": CONSENT,
            "owner_user_id": str(TEST_USER_ID),
        },
    )
    assert lead_res.status_code == 201, lead_res.text
    lead = lead_res.json()
    lead_id = lead["id"]

    # 1-2. Two calls on the lead via /leads/{id}/calls (so status moves to contacted and it can qualify)
    c1_res = await async_client.post(f"{BASE}/leads/{lead_id}/calls", json={"summary": "First intro call"})
    assert c1_res.status_code == 201, c1_res.text
    c2_res = await async_client.post(f"{BASE}/leads/{lead_id}/calls", json={"summary": "Discovery call"})
    assert c2_res.status_code == 201, c2_res.text

    # Qualify lead -> Customer + Opportunity
    lead_detail = (await async_client.get(f"{BASE}/leads/{lead_id}")).json()
    qual = await async_client.post(
        f"{BASE}/leads/{lead_id}/qualify",
        json={
            "new_client": {
                "name": "Nile Works Pvt Ltd",
                "legal_name": "Nile Works Pvt Ltd",
                "billing_address": ADDRESS,
                "owner_user_id": str(TEST_USER_ID),
            },
            "opportunity": {
                "name": "Nile Cloud Rollout",
                "expected_value": {"amount": 250000.0, "currency": "INR"},
                "expected_close_date": "2026-12-31",
            },
        },
        headers={"If-Match": f'"{lead_detail["version"]}"'},
    )
    assert qual.status_code == 200, qual.text
    client_id = qual.json()["client"]["id"]
    opp_id = qual.json()["opportunity"]["id"]

    # Create a contract linked to the customer + opportunity
    contract = Contract(
        organization_id=TEST_ORG_ID,
        client_id=uuid.UUID(client_id),
        opportunity_id=uuid.UUID(opp_id),
        contract_no="CT-2026-099",
        contract_type="retainer",
        status="active",
        start_date=date(2026, 11, 1),
        total_value=250000,
    )
    db_session.add(contract)
    await db_session.commit()
    contract_id = str(contract.id)

    now = datetime.now(timezone.utc)
    # 3. Meeting on the opportunity
    t3 = now + timedelta(hours=1)
    meeting_id = str(uuid.uuid4())
    opp_act = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.opportunity", "id": opp_id},
            "activity_type": "meeting",
            "occurred_at": t3.isoformat(),
            "summary": "Solution walkthrough",
            "meeting_id": meeting_id,
        },
    )
    assert opp_act.status_code == 201, opp_act.text

    # 4. Note on the contract
    t4 = now + timedelta(hours=2)
    contract_act = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.contract", "id": contract_id},
            "activity_type": "note",
            "occurred_at": t4.isoformat(),
            "summary": "Kickoff dates confirmed",
        },
    )
    assert contract_act.status_code == 201, contract_act.text

    # 5. Call on the customer
    t5 = now + timedelta(hours=3)
    client_act = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.client", "id": client_id},
            "activity_type": "call",
            "occurred_at": t5.isoformat(),
            "summary": "Monthly check-in",
        },
    )
    assert client_act.status_code == 201, client_act.text

    expected_summaries = [
        "Monthly check-in",
        "Kickoff dates confirmed",
        "Solution walkthrough",
        "Discovery call",
        "First intro call",
    ]
    expected_on = [
        {"type": "commercial.client", "id": client_id, "label": "Nile Works Pvt Ltd"},
        {"type": "commercial.contract", "id": contract_id, "label": "CT-2026-099"},
        {"type": "commercial.opportunity", "id": opp_id, "label": "Nile Cloud Rollout"},
        {"type": "commercial.lead", "id": lead_id, "label": "Priya Nair"},
        {"type": "commercial.lead", "id": lead_id, "label": "Priya Nair"},
    ]

    for param_name, param_val in (
        ("client_id", client_id),
        ("lead_id", lead_id),
        ("opportunity_id", opp_id),
        ("contract_id", contract_id),
    ):
        res = await async_client.get(f"{BASE}/activities/history", params={param_name: param_val})
        assert res.status_code == 200, (param_name, res.text)
        rows = res.json()["data"]
        assert [r["summary"] for r in rows] == expected_summaries
        assert [r["on"] for r in rows] == expected_on


async def test_unqualified_lead_history_other_org_404_and_invalid_history_params(async_client, db_session):
    own_lead = Lead(
        organization_id=TEST_ORG_ID,
        vertical_id=uuid.uuid4(),
        name="Standalone Co",
        company_name="Standalone Co",
        owner_user_id=TEST_USER_ID,
        status="new",
    )
    db_session.add(own_lead)
    await db_session.commit()
    own_lead_id = str(own_lead.id)
    await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.lead", "id": own_lead_id},
            "activity_type": "call",
            "occurred_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).isoformat(),
            "summary": "Pre-qualify call",
        },
    )

    own_hist = await async_client.get(f"{BASE}/activities/history", params={"lead_id": own_lead_id})
    assert own_hist.status_code == 200
    assert [(r["summary"], r["on"]["label"]) for r in own_hist.json()["data"]] == [
        ("Pre-qualify call", "Standalone Co")
    ]

    # Zero or multiple anchor parameters -> 422
    assert (await async_client.get(f"{BASE}/activities/history")).status_code == 422
    assert (
        await async_client.get(
            f"{BASE}/activities/history", params={"lead_id": own_lead_id, "client_id": str(uuid.uuid4())}
        )
    ).status_code == 422

    # Anchor belonging to another organization -> 404
    other_org = uuid.uuid4()
    other_client = Client(
        organization_id=other_org, code="CL-OTHER", name="Other", client_type="company", owner_user_id=uuid.uuid4()
    )
    other_lead = Lead(
        organization_id=other_org,
        vertical_id=uuid.uuid4(),
        name="Other Lead",
        contact_name="Other",
        owner_user_id=uuid.uuid4(),
        status="new",
    )
    db_session.add_all([other_client, other_lead])
    await db_session.commit()

    assert (await async_client.get(f"{BASE}/activities/history", params={"client_id": str(other_client.id)})).status_code == 404
    assert (await async_client.get(f"{BASE}/activities/history", params={"lead_id": str(other_lead.id)})).status_code == 404


async def test_history_paging_over_30_items(async_client, db_session):
    client = Client(
        organization_id=TEST_ORG_ID,
        code="CL-PAGE-35",
        name="Paging Customer",
        client_type="company",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(client)
    await db_session.flush()
    opp = Opportunity(
        organization_id=TEST_ORG_ID,
        client_id=client.id,
        name="Paging Opp",
        status="qualification",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(opp)
    await db_session.flush()

    base_dt = datetime(2026, 6, 1, 8, 0, 0)
    for i in range(35):
        subj_type = "commercial.client" if i % 2 == 0 else "commercial.opportunity"
        subj_id = client.id if i % 2 == 0 else opp.id
        db_session.add(
            Activity(
                organization_id=TEST_ORG_ID,
                subject_type=subj_type,
                subject_id=subj_id,
                activity_type="note",
                owner_user_id=TEST_USER_ID,
                occurred_at=base_dt + timedelta(minutes=i),
                summary=f"History item {i}",
            )
        )
    await db_session.commit()

    seen = []
    cursor = None
    while True:
        params = {"client_id": str(client.id), "limit": 10}
        if cursor:
            params["cursor"] = cursor
        res = await async_client.get(f"{BASE}/activities/history", params=params)
        assert res.status_code == 200, res.text
        body = res.json()
        seen.extend(body["data"])
        if not body["page"]["has_more"]:
            break
        cursor = body["page"]["next_cursor"]
        assert cursor

    assert len(seen) == 35
    assert [row["summary"] for row in seen] == [f"History item {i}" for i in range(34, -1, -1)]


async def test_meeting_id_validation_duplicate_conflict_and_internal_upsert(async_client, db_session):
    client = Client(
        organization_id=TEST_ORG_ID,
        code="CL-MTG-1",
        name="Meeting Sync Client",
        client_type="company",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(client)
    await db_session.flush()
    opp = Opportunity(
        organization_id=TEST_ORG_ID,
        client_id=client.id,
        name="Meeting Sync Opp",
        status="qualification",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(opp)
    await db_session.commit()

    meeting_id = uuid.uuid4()
    # meeting_id on non-meeting activity -> 422
    bad_call = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.opportunity", "id": str(opp.id)},
            "activity_type": "call",
            "occurred_at": "2026-12-03T10:00:00Z",
            "summary": "Not a meeting",
            "meeting_id": str(meeting_id),
        },
    )
    assert bad_call.status_code == 422

    # First manual log of this meeting on opportunity -> 201
    manual = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.opportunity", "id": str(opp.id)},
            "activity_type": "meeting",
            "occurred_at": "2026-12-03T10:00:00Z",
            "summary": "Manual note before approval",
            "meeting_id": str(meeting_id),
        },
    )
    assert manual.status_code == 201, manual.text
    assert manual.json()["meeting_id"] == str(meeting_id)

    # Second manual log of the SAME meeting on the SAME record -> 409 MEETING_ALREADY_LOGGED
    dup = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.opportunity", "id": str(opp.id)},
            "activity_type": "meeting",
            "occurred_at": "2026-12-03T10:00:00Z",
            "summary": "Duplicate log",
            "meeting_id": str(meeting_id),
        },
    )
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "MEETING_ALREADY_LOGGED"

    # Internal upsert for the opportunity (already logged by hand) -> 200 and keeps manual notes intact
    internal_opp = await async_client.post(
        f"{BASE}/internal/activities",
        json={
            "organization_id": str(TEST_ORG_ID),
            "subject": {"type": "revenue.opportunity", "id": str(opp.id)},
            "activity_type": "meeting",
            "occurred_at": "2026-12-03T10:00:00Z",
            "summary": "Minutes v1 approved: Sync Meeting",
            "outcome": "Minutes v1 approved",
            "meeting_id": str(meeting_id),
            "owner_user_id": str(TEST_USER_ID),
            "source": {"type": "management.meeting", "id": str(meeting_id)},
        },
    )
    assert internal_opp.status_code == 200, internal_opp.text
    assert internal_opp.json()["id"] == manual.json()["id"]
    assert internal_opp.json()["summary"] == "Manual note before approval"
    assert internal_opp.json()["outcome"] is None

    # Verify the hand-logged entry also stayed untouched in DB
    row = (await db_session.execute(select(Activity).where(Activity.id == uuid.UUID(manual.json()["id"])))).scalar_one()
    assert row.summary == "Manual note before approval"
    assert row.outcome is None

    # Internal sync for the customer (different subject) with the same meeting_id -> 201, then v2 updates -> 200
    internal_cust_v1 = await async_client.post(
        f"{BASE}/internal/activities",
        json={
            "organization_id": str(TEST_ORG_ID),
            "subject": {"type": "revenue.client", "id": str(client.id)},
            "activity_type": "meeting",
            "occurred_at": "2026-12-03T10:00:00Z",
            "summary": "Minutes v1 approved: Sync Meeting",
            "outcome": "Minutes v1 approved",
            "meeting_id": str(meeting_id),
            "owner_user_id": str(TEST_USER_ID),
            "source": {"type": "management.meeting", "id": str(meeting_id)},
        },
    )
    assert internal_cust_v1.status_code == 201, internal_cust_v1.text
    assert internal_cust_v1.json()["source"] == {
        "type": "management.meeting",
        "id": str(uuid.uuid5(meeting_id, f"commercial.client:{client.id}")),
    }

    internal_cust_v2 = await async_client.post(
        f"{BASE}/internal/activities",
        json={
            "organization_id": str(TEST_ORG_ID),
            "subject": {"type": "revenue.client", "id": str(client.id)},
            "activity_type": "meeting",
            "occurred_at": "2026-12-03T10:00:00Z",
            "summary": "Minutes v2 approved: Sync Meeting\n- Updated budget",
            "outcome": "Minutes v2 approved",
            "meeting_id": str(meeting_id),
            "owner_user_id": str(TEST_USER_ID),
            "source": {"type": "management.meeting", "id": str(meeting_id)},
        },
    )
    assert internal_cust_v2.status_code == 200, internal_cust_v2.text
    assert internal_cust_v2.json()["id"] == internal_cust_v1.json()["id"]
    assert internal_cust_v2.json()["summary"] == "Minutes v2 approved: Sync Meeting\n- Updated budget"

    opp_rows = (
        await db_session.execute(
            select(Activity).where(Activity.meeting_id == meeting_id, Activity.subject_id == opp.id)
        )
    ).scalars().all()
    cust_rows = (
        await db_session.execute(
            select(Activity).where(Activity.meeting_id == meeting_id, Activity.subject_id == client.id)
        )
    ).scalars().all()
    assert len(opp_rows) == 1 and len(cust_rows) == 1


async def test_website_style_commercial_lead_log_makes_one_follow_up_and_no_outbox_task(
    async_client, fake_delivery, db_session
):
    lead = Lead(
        organization_id=TEST_ORG_ID,
        vertical_id=uuid.uuid4(),
        name="Web Lead",
        contact_name="Asha Patel",
        owner_user_id=TEST_USER_ID,
        status="new",
    )
    db_session.add(lead)
    await db_session.commit()

    res = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.lead", "id": str(lead.id)},
            "activity_type": "note",
            "occurred_at": "2026-12-04T09:00:00Z",
            "summary": "Requested brochure",
            "follow_up": {"title": "Call Asha", "due_at": "2026-12-10T12:00:00Z"},
            "task": {"mode": "record", "follow_up": True},
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert len(fake_delivery.recorded) == 1
    assert fake_delivery.recorded[0]["completion"].follow_up_title == "Call Asha"
    assert body["follow_up_task"]["title"] == "Call Asha"
    outbox_rows = (
        await db_session.execute(select(Outbox).where(Outbox.aggregate_id == lead.id))
    ).scalars().all()
    assert outbox_rows == []


async def test_history_includes_unlinked_lead_referenced_by_customer_opportunity(async_client, db_session):
    client = Client(
        organization_id=TEST_ORG_ID,
        code="CL-LEGACY-1",
        name="Legacy Account",
        client_type="company",
        owner_user_id=TEST_USER_ID,
    )
    lead = Lead(
        organization_id=TEST_ORG_ID,
        vertical_id=uuid.uuid4(),
        name="Legacy Lead",
        contact_name="Rohan Verma",
        client_id=None,
        owner_user_id=TEST_USER_ID,
        status="qualified",
    )
    db_session.add_all([client, lead])
    await db_session.flush()
    opp = Opportunity(
        organization_id=TEST_ORG_ID,
        client_id=client.id,
        lead_id=lead.id,
        name="Legacy Deal",
        status="qualification",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(opp)
    await db_session.commit()

    act_res = await async_client.post(
        f"{BASE}/activities",
        json={
            "subject": {"type": "commercial.lead", "id": str(lead.id)},
            "activity_type": "call",
            "occurred_at": "2026-12-02T10:00:00Z",
            "summary": "Legacy intro call",
        },
    )
    assert act_res.status_code == 201, act_res.text

    hist = await async_client.get(f"{BASE}/activities/history", params={"client_id": str(client.id)})
    assert hist.status_code == 200, hist.text
    rows = hist.json()["data"]
    assert len(rows) == 1
    assert rows[0]["summary"] == "Legacy intro call"
    assert rows[0]["on"] == {"type": "commercial.lead", "id": str(lead.id), "label": "Rohan Verma"}


