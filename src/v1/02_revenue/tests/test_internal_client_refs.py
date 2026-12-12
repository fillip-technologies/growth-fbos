"""Tests for Revenue /internal/clients/refs endpoint used by Assets secrets vault."""

import uuid

import pytest

from config import settings
from models.client import Client
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

PATH = "/api/revenue/v1/internal/clients/refs"


async def test_client_refs_requires_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID), "id": [str(uuid.uuid4())]}
    assert (await async_client.get(PATH, params=params)).status_code == 403
    assert (
        await async_client.get(PATH, params=params, headers={"X-FBOS-Internal-Token": "wrong"})
    ).status_code == 403
    res = await async_client.get(PATH, params=params, headers={"X-FBOS-Internal-Token": "s3cret"})
    assert res.status_code == 200
    assert res.json() == {"data": []}


async def test_client_refs_returns_only_same_org_and_caps_at_200(async_client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    other_org = uuid.uuid4()

    mine = Client(
        organization_id=TEST_ORG_ID,
        code="CLI-1",
        name="Acme Corp",
        client_type="company",
        status="active",
        owner_user_id=TEST_USER_ID,
    )
    inactive = Client(
        organization_id=TEST_ORG_ID,
        code="CLI-2",
        name="Old Corp",
        client_type="company",
        status="inactive",
        owner_user_id=TEST_USER_ID,
    )
    other = Client(
        organization_id=other_org,
        code="CLI-3",
        name="Foreign Corp",
        client_type="company",
        status="active",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add_all([mine, inactive, other])
    await db_session.commit()

    headers = {"X-FBOS-Internal-Token": "s3cret"}
    res = await async_client.get(
        PATH,
        params={
            "organization_id": str(TEST_ORG_ID),
            "id": [str(mine.id), str(inactive.id), str(other.id), str(uuid.uuid4())],
        },
        headers=headers,
    )
    assert res.status_code == 200, res.text
    rows = {row["id"]: row for row in res.json()["data"]}
    assert rows == {
        str(mine.id): {"id": str(mine.id), "code": "CLI-1", "name": "Acme Corp", "status": "active"},
        str(inactive.id): {"id": str(inactive.id), "code": "CLI-2", "name": "Old Corp", "status": "inactive"},
    }

    padding_ids = [str(uuid.uuid4()) for _ in range(200)]
    capped = await async_client.get(
        PATH,
        params={"organization_id": str(TEST_ORG_ID), "id": [*padding_ids, str(mine.id)]},
        headers=headers,
    )
    assert capped.status_code == 200
    assert capped.json() == {"data": []}
