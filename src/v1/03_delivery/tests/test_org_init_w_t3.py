"""Tests for W-T3: revenue_activities defaults on for new companies while keeping existing companies untouched."""

import uuid

import pytest

from config import settings
from models.settings import DeliverySettings
from tests.conftest import TEST_ORG_ID
from tests.test_smoke import BASE, ok

pytestmark = pytest.mark.asyncio

INIT_PATH = f"{BASE}/internal/organizations/initialize"


async def test_initialize_new_org_turns_on_revenue_activities_and_preserves_existing(
    async_client, db_session, monkeypatch
):
    monkeypatch.setattr(settings, "internal_service_token", "init-tok")
    new_org = uuid.uuid4()

    # Requires internal token
    assert (await async_client.post(INIT_PATH, json={"organization_id": str(new_org)})).status_code == 403

    res = await ok(
        await async_client.post(
            INIT_PATH,
            json={"organization_id": str(new_org)},
            headers={"X-FBOS-Internal-Token": "init-tok"},
        ),
        200,
    )
    assert res["revenue_activities"] is True

    # Existing company with settings already saved stays untouched
    db_session.add(DeliverySettings(organization_id=TEST_ORG_ID, revenue_activities=False))
    await db_session.commit()

    existing_res = await ok(
        await async_client.post(
            INIT_PATH,
            json={"organization_id": str(TEST_ORG_ID)},
            headers={"X-FBOS-Internal-Token": "init-tok"},
        ),
        200,
    )
    assert existing_res["revenue_activities"] is False
