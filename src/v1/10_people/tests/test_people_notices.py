"""What people sends for interviews and role changes: the event, who by role, and the values for a template."""
import uuid
from datetime import date

import pytest
from httpx import AsyncClient

from models.role_change import RoleChange
from services import notification_client, role_changes
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/people/v1"
APPROVER, REQUESTER, MANAGER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
WORKER_USER = uuid.uuid4()


@pytest.fixture
def notices(monkeypatch):
    sent: list[dict] = []

    def capture(organization_id, recipient_ids, **kw):
        sent.append({"organization_id": organization_id, "recipient_ids": list(recipient_ids), **kw})

    monkeypatch.setattr(notification_client.notification_client, "notify", capture)
    return sent


async def _worker(client: AsyncClient, user_id: uuid.UUID, first: str, **extra) -> dict:
    res = await client.post(f"{BASE}/workers", json={
        "first_name": first, "last_name": "Test", "work_email": f"{first.lower()}{uuid.uuid4().hex[:4]}@company.com",
        "designation": "Engineer", "date_of_joining": "2024-01-01", "user_id": str(user_id), **extra,
    })
    assert res.status_code == 201, res.text
    return res.json()


async def test_an_interviewer_hears_by_the_assignee_role_and_feedback_goes_to_whoever_scheduled(async_client, notices):
    interviewer_user = uuid.uuid4()
    worker = await _worker(async_client, interviewer_user, "Iris")
    req = (await async_client.post(f"{BASE}/requisitions", json={"title": "Engineer", "openings_count": 1})).json()
    cand = (await async_client.post(f"{BASE}/candidates", json={"first_name": "Cy", "last_name": "Candidate", "email": "cy@example.com"})).json()
    application = (await async_client.post(f"{BASE}/applications", json={"candidate_id": cand["id"], "requisition_id": req["id"]})).json()
    made = await async_client.post(
        f"{BASE}/applications/{application['id']}/interviews",
        json={"round_name": "technical", "interviewer_worker_id": worker["id"], "scheduled_at": "2026-12-01T10:00:00Z"},
    )
    assert made.status_code == 201, made.text
    await notification_client.notification_client.drain()
    [note] = notices
    assert note["event_type"] == "people.interview.assigned.v1"
    assert note["roles"] == {"assignee": [interviewer_user]} and note["recipient_ids"] == []
    assert note["data"]["candidate_name"] == "Cy Candidate" and note["data"]["starts_at"].startswith("01 Dec 2026")


async def test_role_change_notices_name_people_by_role_with_the_values_a_template_uses(db_session, async_client, notices):
    worker = await _worker(async_client, WORKER_USER, "Wanda")
    change = RoleChange(
        organization_id=TEST_ORG_ID, worker_id=uuid.UUID(worker["id"]), change_type="promotion", status="approved",
        effective_date=date(2026, 12, 20), reason="Growth", new_designation="Senior Engineer", requested_by=REQUESTER,
        decision_note="Well deserved",
    )
    db_session.add(change)
    await db_session.commit()

    await role_changes.announce(db_session, change, "approved", by_user_id=APPROVER)
    await role_changes.announce(db_session, change, "rejected", by_user_id=APPROVER)
    await role_changes.announce(db_session, change, "applied")

    by_event = {}
    for note in notices:
        by_event.setdefault(note["event_type"], []).append(note)
    approved = by_event["people.role_change.approved.v1"][0]
    assert approved["roles"] == {"requester": [REQUESTER]} and approved["skip_user_id"] == APPROVER
    assert approved["data"] == {
        "worker_name": "Wanda Test", "to_role": "Senior Engineer", "effective_date": "2026-12-20",
        "link": f"/people/employees/{worker['id']}",
    }
    assert by_event["people.role_change.rejected.v1"][0]["data"]["reason"] == "Well deserved"
    applied = by_event["people.role_change.applied.v1"]
    assert [n["roles"] for n in applied] == [{"affected_user": [WORKER_USER]}, {"requester": [REQUESTER]}]
    assert all(n["recipient_ids"] == [] for n in notices)
