"""/internal/summaries/delivery and /internal/cost-entries: internal service feeds behind the internal token."""
from datetime import date
import uuid

import pytest

from config import settings
from models.financial import CostEntry
from tests.conftest import TEST_ORG_ID
from tests.test_smoke import BASE, create_project, ok

pytestmark = pytest.mark.asyncio

PATH = "/api/delivery/v1/internal/summaries/delivery"
OCTOBER = {"organization_id": str(TEST_ORG_ID), "from": "2026-10-01", "to": "2026-10-31"}


async def test_answers_for_the_named_organization(async_client):
    client = async_client
    res = await client.get(PATH, params=OCTOBER)
    assert res.status_code == 200, res.text
    assert "projects" in res.json()


async def test_needs_the_internal_token(async_client, monkeypatch):
    client = async_client
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    assert (await client.get(PATH, params=OCTOBER)).status_code == 403
    assert (await client.get(PATH, params=OCTOBER, headers={"X-FBOS-Internal-Token": "wrong"})).status_code == 403
    assert (await client.get(PATH, params=OCTOBER, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


async def test_checks_the_period_like_the_public_summary(async_client):
    client = async_client
    res = await client.get(PATH, params={**OCTOBER, "from": "2026-11-01"})
    assert res.status_code == 422, res.text


async def test_internal_cost_entries_feed_returns_org_entries(async_client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    project = await create_project(async_client, name="Cost Feed Project")
    entry_id = uuid.uuid4()
    event_id = uuid.uuid4()
    db_session.add(
        CostEntry(
            id=entry_id,
            work_unit_id=uuid.UUID(project["id"]),
            category="travel",
            amount=1250.50,
            currency="INR",
            occurred_on=date(2026, 10, 15),
            source_type="manual",
            source_ref="INV-1",
            source_event_id=event_id,
        )
    )
    await db_session.commit()

    url = "/api/delivery/v1/internal/cost-entries"
    assert (await async_client.get(url, params=OCTOBER)).status_code == 403
    res = await ok(
        await async_client.get(
            url,
            params={**OCTOBER, "project_id": project["id"]},
            headers={"X-FBOS-Internal-Token": "s3cret"},
        )
    )
    assert res["data"] == [
        {
            "id": str(entry_id),
            "project_id": project["id"],
            "work_unit_id": project["id"],
            "category": "travel",
            "amount": 1250.5,
            "currency": "INR",
            "occurred_on": "2026-10-15",
            "source_type": "manual",
            "source_ref": "INV-1",
            "source_event_id": str(event_id),
        }
    ]
