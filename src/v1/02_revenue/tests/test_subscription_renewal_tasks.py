"""S-4: a client subscription's renewal task (queued N days before, closed when it no longer applies)."""

from datetime import date, datetime, time, timedelta, timezone
import uuid

import httpx
import pytest
from sqlalchemy import select

from models.client import Client
from models.outbox import Outbox
from services.outbox_tasks import (
    CLOSE_EVENT,
    UPSERT_EVENT,
    enqueue_due_subscription_renewals,
    subscription_renewal_link_key,
)
from tests.conftest import TEST_ORG_ID
from tests.test_client_service_money_and_reminders import _provider, _service
from tests.test_client_services import BASE, _create_client

pytestmark = pytest.mark.asyncio


async def _subscription(async_client: httpx.AsyncClient, renewal_date, **body) -> dict:
    client_id, provider_id = await _create_client(async_client), await _provider(async_client)
    renewal = renewal_date.isoformat() if renewal_date else None
    res = await _service(async_client, client_id, provider_id, renewal_date=renewal, **body)
    assert res.status_code == 201, res.json()
    return res.json()


async def _rows(db_session, event_type: str, record_id) -> list[Outbox]:
    return list(
        (
            await db_session.execute(
                select(Outbox).where(
                    Outbox.event_type == event_type,
                    Outbox.aggregate_type == "client_service",
                    Outbox.aggregate_id == uuid.UUID(str(record_id)),
                )
            )
        ).scalars().all()
    )


async def _set_days(async_client: httpx.AsyncClient, days) -> httpx.Response:
    current = await async_client.get(f"{BASE}/finance-settings")
    return await async_client.patch(
        f"{BASE}/finance-settings",
        json={"subscription_renewal_task_days": days},
        headers={"If-Match": current.headers["ETag"]},
    )


async def test_queued_once_with_the_exact_payload(async_client, db_session):
    today = date.today()
    renews = today + timedelta(days=10)
    sub = await _subscription(async_client, renews, auto_renew=True)

    assert await enqueue_due_subscription_renewals(db_session, organization_id=TEST_ORG_ID) >= 1
    await db_session.flush()
    assert await enqueue_due_subscription_renewals(db_session, organization_id=TEST_ORG_ID) == 0

    rows = await _rows(db_session, UPSERT_EVENT, sub["id"])
    assert len(rows) == 1
    payload = rows[0].payload
    assert payload["link_key"] == f"revenue.client_service:{sub['id']}:renewal:{renews.isoformat()}"
    assert payload["link_key"] == subscription_renewal_link_key(uuid.UUID(sub["id"]), renews)
    assert payload["event_key"] == "revenue.client_service.renewal"
    assert payload["subject"] == {"type": "revenue.client_service", "id": sub["id"]}
    assert payload["assignee_rule"] == {"type": "record_owner"}
    assert payload["title"] == "Renew acme.com for Acme Traders"
    due_day = max(today, renews - timedelta(days=7))
    assert payload["due_at"] == datetime.combine(due_day, time(17, 0), tzinfo=timezone.utc).isoformat()
    assert payload["description"].endswith(f"renews on {renews.isoformat()}. It renews automatically.")


async def test_window_follows_the_company_setting(async_client, db_session):
    sub = await _subscription(async_client, date.today() + timedelta(days=20))
    await enqueue_due_subscription_renewals(db_session, organization_id=TEST_ORG_ID)
    assert await _rows(db_session, UPSERT_EVENT, sub["id"]) == []

    res = await _set_days(async_client, 30)
    assert res.status_code == 200, res.json()
    assert res.json()["subscription_renewal_task_days"] == 30
    assert (await async_client.get(f"{BASE}/finance-settings")).json()["subscription_renewal_task_days"] == 30

    await enqueue_due_subscription_renewals(db_session, organization_id=TEST_ORG_ID)
    await db_session.flush()
    assert len(await _rows(db_session, UPSERT_EVENT, sub["id"])) == 1


async def test_zero_turns_it_off(async_client, db_session):
    assert (await _set_days(async_client, 0)).status_code == 200
    sub = await _subscription(async_client, date.today() + timedelta(days=3))
    await enqueue_due_subscription_renewals(db_session, organization_id=TEST_ORG_ID)
    assert await _rows(db_session, UPSERT_EVENT, sub["id"]) == []


async def test_inactive_past_or_dateless_are_not_queued(async_client, db_session):
    inactive = await _subscription(async_client, date.today() + timedelta(days=5), status="expired")
    past = await _subscription(async_client, date.today() - timedelta(days=1))
    dateless = await _subscription(async_client, None)
    await enqueue_due_subscription_renewals(db_session, organization_id=TEST_ORG_ID)
    for sub in (inactive, past, dateless):
        assert await _rows(db_session, UPSERT_EVENT, sub["id"]) == []


async def test_default_is_15_days(async_client):
    assert (await async_client.get(f"{BASE}/finance-settings")).json()["subscription_renewal_task_days"] == 15


@pytest.mark.parametrize("days", [91, -1])
async def test_setting_out_of_range_is_refused(async_client, days):
    assert (await _set_days(async_client, days)).status_code == 422


async def _patch(async_client: httpx.AsyncClient, sub: dict, **body) -> dict:
    res = await async_client.patch(
        f"{BASE}/client-services/{sub['id']}", json=body, headers={"If-Match": f'"{sub["version"]}"'}
    )
    assert res.status_code == 200, res.json()
    return res.json()


async def test_moving_the_date_closes_the_old_task(async_client, db_session):
    old = date.today() + timedelta(days=10)
    sub = await _subscription(async_client, old)
    await _patch(async_client, sub, renewal_date=(old + timedelta(days=365)).isoformat())

    closes = await _rows(db_session, CLOSE_EVENT, sub["id"])
    assert [(c.payload["link_key"], c.payload["outcome"]) for c in closes] == [
        (subscription_renewal_link_key(uuid.UUID(sub["id"]), old), "renewal_date_moved")
    ]


async def test_ending_the_subscription_closes_its_task(async_client, db_session):
    renews = date.today() + timedelta(days=10)
    sub = await _subscription(async_client, renews)
    await _patch(async_client, sub, status="cancelled")

    closes = await _rows(db_session, CLOSE_EVENT, sub["id"])
    assert [(c.payload["link_key"], c.payload["outcome"]) for c in closes] == [
        (subscription_renewal_link_key(uuid.UUID(sub["id"]), renews), "subscription_ended")
    ]


async def test_other_edits_queue_no_close(async_client, db_session):
    sub = await _subscription(async_client, date.today() + timedelta(days=10))
    await _patch(async_client, sub, notes="Renew through the reseller")
    assert await _rows(db_session, CLOSE_EVENT, sub["id"]) == []


async def test_delete_closes_its_task(async_client, db_session):
    renews = date.today() + timedelta(days=10)
    sub = await _subscription(async_client, renews)
    res = await async_client.delete(f"{BASE}/client-services/{sub['id']}")
    assert res.status_code == 204, res.text

    closes = await _rows(db_session, CLOSE_EVENT, sub["id"])
    assert [(c.payload["link_key"], c.payload["outcome"]) for c in closes] == [
        (subscription_renewal_link_key(uuid.UUID(sub["id"]), renews), "subscription_deleted")
    ]


async def test_record_owner_answers_for_a_subscription(async_client, db_session):
    sub = await _subscription(async_client, None)
    owner = str((await db_session.get(Client, uuid.UUID(sub["client_id"]))).owner_user_id)
    res = await async_client.get(
        f"{BASE}/internal/record-owner",
        params={"organization_id": str(TEST_ORG_ID), "subject_type": "revenue.client_service", "subject_id": sub["id"]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["owner_user_id"] == owner

    other_org = await async_client.get(
        f"{BASE}/internal/record-owner",
        params={"organization_id": str(uuid.uuid4()), "subject_type": "client_service", "subject_id": sub["id"]},
    )
    assert other_org.json()["owner_user_id"] is None
