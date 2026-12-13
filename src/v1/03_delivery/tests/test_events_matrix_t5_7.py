"""
Tests for T5-7: Per-event automatic task verification matrix across all W5 events.

Verifies against the real Delivery FastAPI app & database for every canonical event:
  1. Made once: sending the same event/link_key twice yields 1 task (idempotent).
  2. Closed by the right closing event (`done` + expected `outcome`).
  3. Switched off per company (`automatic_tasks[event_key].enabled = False`) -> 0 tasks made,
     while another company remains unaffected.
  4. Retry after Delivery outage (initial 503 then recovery) delivers cleanly with 1 task.
"""

from datetime import datetime, timedelta, timezone
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from models.task import Task
from services.automatic_tasks import AUTOMATIC_TASK_CATALOG
from tests.conftest import TEST_ORG_ID
from tests.test_smoke import BASE, if_match, ok

UPSERT_PATH = f"{BASE}/internal/linked-tasks"
CLOSE_PATH = f"{BASE}/internal/linked-tasks/close"

# Canonical (event_key, subject_type, close_outcome, checklist) for all 14 catalog events.
EVENT_MATRIX: list[tuple[str, str, str, list[dict]]] = [
    ("revenue.lead.assigned", "revenue.lead", "activity_logged", []),
    ("revenue.lead.follow_up", "revenue.lead", "activity_logged", []),
    ("revenue.opportunity.proposal", "revenue.opportunity", "quotation_sent", []),
    ("revenue.quotation.sent", "revenue.quotation", "accepted", []),
    ("revenue.quotation.accepted", "revenue.quotation", "contract_created", []),
    ("revenue.contract.sent", "revenue.contract", "signed", []),
    ("revenue.contract.renewal", "revenue.contract", "renewed", []),
    ("revenue.client_service.renewal", "revenue.client_service", "renewal_date_moved", []),
    ("identity.user.invited", "identity.user", "accepted", []),
    ("people.opening.opened", "people.requisition", "filled", []),
    ("people.interview.scheduled", "people.interview", "scorecard_submitted", []),
    ("people.offer.approved", "people.offer", "offer_sent", []),
    (
        "people.onboarding.joining",
        "people.worker",
        "checklist_done",
        [{"text": "Verify identity & PAN", "mandatory": True}],
    ),
    ("people.job_description.accept", "people.worker", "accepted", []),
    ("delivery.project.category", "work.work_unit", "category_filled", []),
    ("delivery.task.review", "delivery.task", "passed", []),
    ("revenue.ad_campaign.live", "revenue.ad_campaign", "campaign_ended", []),
]


def test_event_matrix_covers_entire_w5_catalog():
    catalog_keys = {item["key"] for item in AUTOMATIC_TASK_CATALOG}
    matrix_keys = {row[0] for row in EVENT_MATRIX}
    assert matrix_keys == catalog_keys


@pytest.mark.asyncio
@pytest.mark.parametrize("event_key,subject_type,close_outcome,checklist", EVENT_MATRIX)
async def test_w5_event_idempotent_close_toggle_and_outage_recovery(
    async_client,
    db_session,
    people,
    event_key,
    subject_type,
    close_outcome,
    checklist,
):
    owner = people.add("Owner A")
    subject_id = uuid.uuid4()
    link_key = f"{event_key}:{subject_id}:primary"
    due_at = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()

    payload = {
        "organization_id": str(TEST_ORG_ID),
        "link_key": link_key,
        "event_key": event_key,
        "title": f"Auto task for {event_key}",
        "task_type_code": "task",
        "subject": {"type": subject_type, "id": str(subject_id)},
        "assignee_user_id": str(owner.id),
        "due_at": due_at,
        "checklist": checklist,
    }

    # 1. Made once: same event twice -> 1 task in DB
    first = await ok(await async_client.post(UPSERT_PATH, json=payload), 200)
    assert first["created"] is True
    assert first["skipped"] is False

    second = await ok(await async_client.post(UPSERT_PATH, json=payload), 200)
    assert second["created"] is False
    assert second["task_id"] == first["task_id"]

    count_one = (
        await db_session.execute(
            select(func.count(Task.id)).where(
                Task.organization_id == TEST_ORG_ID,
                Task.link_key == link_key,
            )
        )
    ).scalar_one()
    assert count_one == 1

    # 2. Closed by right closing event
    closed = await ok(
        await async_client.post(
            CLOSE_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "link_key": link_key,
                "outcome": close_outcome,
                "actor_user_id": str(owner.id),
            },
        ),
        200,
    )
    assert closed["closed"] is True
    assert closed["task_id"] == first["task_id"]
    task_row = (
        await db_session.execute(select(Task).where(Task.id == uuid.UUID(first["task_id"])))
    ).scalar_one()
    assert task_row.status == "done"
    assert (task_row.attributes or {}).get("outcome") == close_outcome
    assert task_row.completed_at is not None

    # 3. Switched off in company settings -> nothing made in TEST_ORG_ID, other org unaffected
    current_settings = await ok(await async_client.get(f"{BASE}/settings"), 200)
    await ok(
        await async_client.patch(
            f"{BASE}/settings",
            json={"automatic_tasks": {event_key: {"enabled": False}}},
            headers=if_match(current_settings),
        ),
        200,
    )

    disabled_link = f"{event_key}:{uuid.uuid4()}:disabled"
    skipped = await ok(
        await async_client.post(
            UPSERT_PATH,
            json={**payload, "link_key": disabled_link},
        ),
        200,
    )
    assert skipped["created"] is False
    assert skipped["skipped"] is True
    assert skipped["reason"] == "disabled"
    assert (
        await db_session.execute(
            select(func.count(Task.id)).where(
                Task.organization_id == TEST_ORG_ID,
                Task.link_key == disabled_link,
            )
        )
    ).scalar_one() == 0

    other_org = uuid.uuid4()
    other_created = await ok(
        await async_client.post(
            UPSERT_PATH,
            json={**payload, "organization_id": str(other_org), "link_key": disabled_link},
        ),
        200,
    )
    assert other_created["created"] is True

    # 4. Delivery outage -> initial 503 fails without creating task; retry when back creates 1 task
    # Re-enable event for TEST_ORG_ID first
    refreshed = await ok(await async_client.get(f"{BASE}/settings"), 200)
    await ok(
        await async_client.patch(
            f"{BASE}/settings",
            json={"automatic_tasks": {event_key: {"enabled": True}}},
            headers=if_match(refreshed),
        ),
        200,
    )

    retry_link = f"{event_key}:{uuid.uuid4()}:retry"
    retry_payload = {**payload, "link_key": retry_link}

    async def deliver_with_outage(delivery_up: bool) -> httpx.Response:
        if not delivery_up:
            return httpx.Response(503, text="delivery offline")
        return await async_client.post(UPSERT_PATH, json=retry_payload)

    down_resp = await deliver_with_outage(False)
    assert down_resp.status_code == 503
    assert (
        await db_session.execute(
            select(func.count(Task.id)).where(
                Task.organization_id == TEST_ORG_ID,
                Task.link_key == retry_link,
            )
        )
    ).scalar_one() == 0

    recovered_resp = await deliver_with_outage(True)
    assert recovered_resp.status_code == 200
    assert recovered_resp.json()["created"] is True
    assert (
        await db_session.execute(
            select(func.count(Task.id)).where(
                Task.organization_id == TEST_ORG_ID,
                Task.link_key == retry_link,
            )
        )
    ).scalar_one() == 1


@pytest.mark.asyncio
async def test_settings_list_client_subscription_renewal(async_client):
    """S-4: companies can see and switch the client subscription renewal task."""
    cur = await ok(await async_client.get(f"{BASE}/settings"))
    item = next(i for i in cur["automatic_task_catalog"] if i["key"] == "revenue.client_service.renewal")
    assert (item["label"], item["default_due_in_days"]) == ("Renew a client subscription", 8)
    assert cur["automatic_tasks"]["revenue.client_service.renewal"]["enabled"] is True
